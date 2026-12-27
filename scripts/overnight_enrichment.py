#!/usr/bin/env python3
"""
Overnight Weave Contact Enrichment Pipeline

Proper 3-phase enrichment per the Weave SKILL.md Contact Enrichment Lifecycle:
  1. SCOUT PHASE: SearXNG identity-resolved research (Tier 1 public web search)
  2. SIFT PHASE:   Fetch full pages, fall back to Jina Reader for JS-heavy sites
  3. SHERLOCK:     Username/handle expansion (if handles discovered during extraction)

Shared extraction/search/validation logic lives in weave_enrich.py.
This file contains only the batch pipeline orchestration.
"""
import json
import os
import sys
import time
import subprocess
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path

# Derived from this file's own location — <root>/skills/ocas-weave/scripts/ —
# rather than from Path.home(). The old fallback resolved the DATABASE correctly by
# accident (~/.hermes/commons is a symlink into the profile) while reading the
# cooldown history from a different, nearly empty file, so runs looked healthy and
# quietly re-processed contacts that were already done. An explicit AGENT_ROOT still
# takes precedence for the cron wrapper.
_DERIVED_ROOT = Path(__file__).resolve().parents[3]
AGENT_ROOT = Path(os.environ.get("AGENT_ROOT") or _DERIVED_ROOT)
SQLITE_DB = AGENT_ROOT / "commons/db/ocas-weave/weave.sqlite"
PROGRESS_FILE = str(AGENT_ROOT / "data/weave-enrichment/progress.jsonl")
STATS_FILE = str(AGENT_ROOT / "data/weave-enrichment/stats.json")

# Pipeline config
SEARCH_DELAY = 3        # Seconds between searches (legacy; unused by scout path)
SCOUT_TOP_SITES = 300   # maigret site breadth per contact (speed vs coverage)
# Each enriched contact is pushed to Google on its own, the moment it changes.
# The old behaviour ran the WHOLE bidirectional sync every 30 enriched contacts:
# ~10 connections.list pages inbound over all ~980 contacts, a 1000-per-page
# dedupe index, and an etag batchGet for all 566 rows the bulk query selects --
# 4.5 minutes and ~2,500 contact-reads a pass, 32 passes in a 970-contact run.
# That read volume is what earned the HTTP 429s. A targeted push is 2 API calls.
FULL_SYNC_EVERY = 500   # full bidirectional sync every N enriched contacts.
                        # Still needed: INBOUND cannot be done per contact -- it
                        # is how the owner's own Google edits come back -- and
                        # creates need the whole-address-book dedupe index.
# Stop at 8am ET so the nightly job is done before the day starts. Overridable
# for a deliberate full sweep: a 970-contact pass takes ~12h, so a run started
# in the small hours would otherwise be truncated at ~15% by a deadline meant
# for the incremental nightly batch.
DEADLINE_HOUR_ET = int(os.environ.get("WEAVE_DEADLINE_HOUR_ET", "8"))
MIN_CONFIDENCE = 0.7
# Bumped whenever the enrichment pipeline gains a capability. A contact that
# failed under an OLDER version is retried immediately rather than serving out
# its cooldown: the cooldown exists to avoid re-asking the same question, not
# to lock a contact out after the question itself has improved.
PIPELINE_VERSION = "2026-08-24.osint-full"

RETRY_FAILED_DAYS = 1       # first miss: retry tomorrow; doubles per
RETRY_FAILED_MAX_DAYS = 45  # consecutive miss, capped here       # nothing found: retry weekly (was 30 — too long to
                            # wait for pipeline fixes to reach failed contacts)
REFRESH_ENRICHED_DAYS = 90  # data found: re-verify quarterly (jobs and cities change)

# Shared enrichment logic
sys.path.insert(0, str(Path(__file__).parent))
from weave_enrich import (
    log, scout_research_contact, store_scout_findings,
    has_sufficient_anchors,
)
try:
    import profile_pic
except ImportError:
    profile_pic = None

# ─── Weave I/O ──────────────────────────────────────────────────────────────

def get_contacts_needing_enrichment():
    """Query Weave for contacts with gaps, excluding user-provided data."""
    from weave_sqlite import WeaveDB
    weave = WeaveDB(SQLITE_DB)

    _all = 1 if os.environ.get("WEAVE_ENRICH_ALL") == "1" else 0
    rows = weave.execute("""
        SELECT id, name, name_given, name_family, email, phone,
               org, occupation, location_city, location_country,
               source_type, confidence
        FROM persons
        WHERE name IS NOT NULL AND name != ''
          -- Same exclusions the contact-create path applies, and for the same
          -- reasons: a pseudo row is a relation rather than a person, an
          -- archived contact was deliberately retired, and a deceased contact
          -- must never be researched.
          AND COALESCE(is_pseudo, 0) IN (0, '')
          AND COALESCE(is_archived, 0) IN (0, '')
          AND COALESCE(is_deceased, 0) IN (0, '')
          -- A company is not a person, and person-OSINT on one produces
          -- nonsense: a bank record was handed an unrelated individual's
          -- GitHub account, their username, and a CDN asset path as its
          -- website. Cheap pre-filter only -- the rule itself is enforced in
          -- weave_enrich.scout_research_contact(), which every caller reaches.
          AND COALESCE(is_company, 0) = 0
          AND id NOT IN (
              SELECT ct.contact_id FROM book_contact_tags ct
              JOIN book_tags t ON t.id = ct.tag_id
              WHERE LOWER(t.name) = 'company')
          -- Three filters that hold only in normal operation. With
          -- WEAVE_ENRICH_ALL=1 each is neutralised by the bound flag, because
          -- each one turned out to exclude contacts that DO need the work:
          --   * confidence >= 0.9 is self-assigned -- 267 of those rows came
          --     from a bulk import and 25 from the pipeline itself, and 105 of
          --     them still have empty fields.
          --   * "no gaps" only means some earlier version already filled them,
          --     and those versions wrote payload blobs, name-matched strangers
          --     and uncorroborated employers.
          -- The pseudo/archived/deceased exclusions above are NOT overridable
          -- here; they are about who may be researched, not about data quality.
          AND (? = 1 OR (source_type IS NULL OR (source_type != 'user_provided' AND source_type != 'user_correction')))
          AND (? = 1 OR (confidence IS NULL OR confidence < 0.9))
          AND (? = 1 OR ((org IS NULL OR org = '')
            OR (occupation IS NULL OR occupation = '')
            OR (location_city IS NULL OR location_city = '')
            OR (email IS NULL OR email = '')
            OR (phone IS NULL OR phone = '')))
        -- Richer contacts first: every known field is an identity anchor for the
        -- scout queries and the LLM gate, so data-rich contacts are the LIKELIEST
        -- to match well -- the opposite of the old behavior, which skipped them.
        -- ...but only where search can pay off: a contact whose ONLY gap is
        -- phone has nothing the public web reliably provides, so those sort
        -- last (still one attempt each, never skipped).
        ORDER BY ((org IS NULL OR org = '')
                OR (occupation IS NULL OR occupation = '')
                OR (location_city IS NULL OR location_city = '')
                OR (location_country IS NULL OR location_country = '')
                OR (email IS NULL OR email = '')) DESC,
                ((org IS NOT NULL AND org != '')
                + (occupation IS NOT NULL AND occupation != '')
                + (location_city IS NOT NULL AND location_city != '')
                + (location_country IS NOT NULL AND location_country != '')
                + (email IS NOT NULL AND email != '')
                + (phone IS NOT NULL AND phone != '')) DESC,
                record_time DESC
    """, (_all, _all, _all))

    contacts = []
    for row in rows:
        contact = dict(row)
        contact["gaps"] = [f for f in ["org", "occupation", "location_city", "email", "phone"] if not contact.get(f)]
        # A record with no empty field has nothing to FILL, but its values may
        # still have come from a version that fabricated them. In enrich-all mode
        # every field is re-verified instead; the write path is fill-only, so
        # this adds freshly-gated facts to the graph rather than overwriting the
        # record.
        if _all and not contact["gaps"]:
            contact["gaps"] = ["org", "occupation", "location_city", "email", "phone"]
        contacts.append(contact)
    return contacts


def _recalculate_enrichability(weave, contact_id):
    """Recalculate enrichability_score after successful writes."""
    new_score = recalculate_enrichability_sqlite(weave, contact_id)
    if new_score is not None:
        log(f"  ↻ Enrichability updated → {new_score}")


def recalculate_enrichability_sqlite(weave, contact_id):
    """Recalculate enrichability_score for a contact using SQLite backend."""
    import math
    import uuid as _uuid

    ENRICHABLE_FIELDS = ["org", "occupation", "location_city", "email", "phone"]

    rows = weave.execute("""
        SELECT name_given, name_family, email, phone, org,
               occupation, location_city, source_type
        FROM persons WHERE id = ?
    """, (contact_id,))
    if not rows:
        return None
    c = rows[0]
    has = {
        "name_given": bool(c["name_given"]), "name_family": bool(c["name_family"]),
        "email": bool(c["email"]), "phone": bool(c["phone"]),
        "org": bool(c["org"]), "occupation": bool(c["occupation"]),
        "location_city": bool(c["location_city"]),
    }
    source_type = c["source_type"] or "imported"
    remaining_gaps = [f for f in ENRICHABLE_FIELDS if not has.get(f, False)]

    rows = weave.execute("""
        SELECT COUNT(*) as cnt FROM facts f
        JOIN edges e ON f.id = e.target_id
        WHERE e.source_id = ? AND e.rel_type = 'HasFact'
          AND f.source_type = 'web_enrichment'
    """, (contact_id,))
    already_enriched = rows[0]["cnt"] if rows else 0

    rows = weave.execute("SELECT COUNT(*) as cnt FROM edges WHERE source_id = ? AND rel_type = 'Knows'", (contact_id,))
    n_conn = rows[0]["cnt"] if rows else 0

    src_rel = {
        "imported": 1.0, "scout_research": 0.8, "direct": 0.9,
        "user-stated": 0.3, "web_enrichment": 0.4, "inferred": 0.5,
    }.get(source_type, 0.5)

    rows = weave.execute("""
        SELECT f.value FROM facts f
        JOIN edges e ON f.id = e.target_id
        WHERE e.source_id = ? AND e.rel_type = 'HasFact'
          AND f.predicate = 'data_quality_score'
    """, (contact_id,))
    dqs = 5.0
    if rows:
        try:
            dqs = float(rows[0]["value"])
        except Exception:
            pass

    gap_score = min(len(remaining_gaps) * 1.33, 4.0)
    seed_base = 1.0 if (has["name_given"] and has["name_family"]) else 0.5
    seed_final = min(seed_base, 3.0)
    conn_score = min(math.log2(max(n_conn, 1) + 1) * 0.6, 2.0)
    src_score = src_rel * 1.0
    enrich_pen = already_enriched * 0.5
    complete_pen = (dqs / 10.0) * 1.0

    raw = gap_score + seed_final + conn_score + src_score - enrich_pen - complete_pen
    new_score = max(0.0, min(10.0, round(raw, 1)))

    # Delete the old score -- EDGES FIRST, then the facts they point at.
    #
    # Deleting the fact alone leaves its HasFact edge pointing at a row that no
    # longer exists: one stranded edge per contact per run, which is how 25,585
    # of them accumulated (65.6% of every HasFact edge in the store). The same
    # defect was fixed in recalculate_enrichability.py, but this file carries its
    # own second copy of the scoring logic and was missed, so the leak continued
    # from here. Any future change to one copy has to be made to the other; they
    # should really be one function.
    _stale = [r["id"] for r in weave.execute("""
        SELECT f.id FROM facts f
        JOIN edges e ON f.id = e.target_id
        WHERE e.source_id = ? AND e.rel_type = 'HasFact'
          AND f.predicate = 'enrichability_score'
    """, (contact_id,))]
    for _fid in _stale:
        weave.execute("DELETE FROM edges WHERE target_id = ? AND rel_type = 'HasFact'",
                      (_fid,))
        weave.execute("DELETE FROM facts WHERE id = ?", (_fid,))

    # Write new score
    fact_id = str(_uuid.uuid4())
    record_time = datetime.now(timezone.utc).isoformat()
    weave.execute("""
        INSERT INTO facts (id, predicate, value, confidence, source_type, source_ref, record_time)
        VALUES (?, ?, ?, ?, ?, ?, ?)
    """, (fact_id, "enrichability_score", str(new_score), 0.9, "inferred", "enrichability_recalc", record_time))

    edge_id = str(_uuid.uuid4())
    weave.execute_write("""
        INSERT INTO edges (id, source_id, target_id, rel_type, confidence, record_time)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (edge_id, contact_id, fact_id, "HasFact", 0.9, record_time))

    return new_score


# ─── Progress / Stats ───────────────────────────────────────────────────────

def _retry_days_for(consecutive_failures):
    """How long to wait before retrying a contact that found nothing.

    A flat interval was wrong at both ends. It made a contact who missed ONCE
    wait a week -- and the web genuinely does change: a new LinkedIn profile, a
    conference bio or a company team page can appear any day. It also re-asked
    the same unanswerable question weekly forever for the contacts who have
    missed a dozen times running; 180 of them have never yielded anything across
    3,223 logged attempts.

    So the wait doubles with each consecutive miss: 1, 2, 4, 8, 16, 32 days,
    capped. A fresh failure is retried almost immediately, while a chronic one
    backs off on its own without ever being written off entirely.
    """
    n = max(int(consecutive_failures or 1), 1)
    return min(2 ** (n - 1), RETRY_FAILED_MAX_DAYS)


def load_progress():
    """Map contact id -> (last attempt time, whether fields were written).

    Drives the cooldown filter: this was previously collected as a lifetime
    done-set (and then not even applied), but contacts must ROTATE -- recently
    attempted ones sit out, everyone else gets a turn, and every contact comes
    back around because people's data changes over time."""
    latest = {}
    _hist = {}
    if os.path.exists(PROGRESS_FILE):
        with open(PROGRESS_FILE) as f:
            for line in f:
                try:
                    rec = json.loads(line.strip())
                    cid = rec.get("id")
                    ts = datetime.fromisoformat(rec.get("ts", ""))
                    if cid:
                        prev = latest.get(cid)
                        if prev is None or ts > prev[0]:
                            latest[cid] = (ts, bool(rec.get("fields")),
                                           rec.get("pipeline_version", ""))
                        _hist.setdefault(cid, []).append(
                            (ts, bool(rec.get("fields"))))
                except Exception:
                    pass
    # How many times IN A ROW the most recent attempts failed. A contact that
    # missed once is a different case from one that has missed eighteen times,
    # and a single interval cannot serve both.
    for _cid, _h in _hist.items():
        _h.sort()
        _n = 0
        for _ts, _ok in reversed(_h):
            if _ok:
                break
            _n += 1
        latest[_cid] = latest[_cid] + (_n,)
    return latest


_IDENTITY_RANK = {"high": 3, "med": 2, "low": 1, "none": 0, "error": 0}


def _live_scout_fact_count(contact_id):
    """How many still-valid scout facts this contact already holds.

    Distinguishes "nothing could be found" from "everything is already here",
    which the skipped counter previously merged.
    """
    try:
        import sqlite3
        con = sqlite3.connect(str(SQLITE_DB))
        try:
            return con.execute(
                "SELECT COUNT(*) FROM facts f "
                "JOIN edges e ON e.target_id = f.id AND e.rel_type = 'HasFact' "
                "WHERE e.source_id = ? AND f.valid_until IS NULL "
                "AND f.source_type LIKE 'scout%'", (contact_id,)).fetchone()[0]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return 0

def save_progress(contact_id, name, fields_enriched, error=None):
    os.makedirs(os.path.dirname(PROGRESS_FILE), exist_ok=True)
    with open(PROGRESS_FILE, "a") as f:
        json.dump({
            "id": contact_id, "name": name,
            "fields": fields_enriched, "error": error,
            "pipeline_version": PIPELINE_VERSION,
            "ts": datetime.now(timezone.utc).isoformat(),
        }, f)
        f.write("\n")


def save_stats(enriched, failed, skipped, total_processed, session_start):
    os.makedirs(os.path.dirname(STATS_FILE), exist_ok=True)
    stats = {
        "last_session_start": session_start.isoformat(),
        "last_session_end": datetime.now(timezone.utc).isoformat(),
        "session_enriched": enriched, "session_failed": failed,
        "session_skipped": skipped, "total_processed_all_time": total_processed,
    }
    with open(STATS_FILE, "w") as f:
        json.dump(stats, f, indent=2)


def sync_to_google():
    """Run Google Contacts sync."""
    log("Syncing to Google Contacts...")
    try:
        env = os.environ.copy()
        env.setdefault("AGENT_ROOT", str(AGENT_ROOT))
        env.setdefault("HOME", os.path.expanduser("~"))
        result = subprocess.run(
            ["python3", str(AGENT_ROOT / "skills/ocas-weave/scripts/google_sync.py")],
            capture_output=True, text=True, timeout=300, env=env,
        )
        if result.returncode == 0:
            log("Google sync completed successfully")
        else:
            log(f"Google sync returned {result.returncode}: {result.stderr[:300]}")
    except subprocess.TimeoutExpired:
        log("Google sync timed out (5min)")
    except Exception as e:
        log(f"Google sync error: {e}")


def push_contact_to_google(contact_id, name=""):
    """Push THIS contact to Google now, instead of re-syncing the address book.

    Two API calls (one batchGet for the etag and current field values, one
    batchUpdateContacts for the single contact), about 2.5s. Runs in-process so
    there is no interpreter start and no token re-read per contact.

    Every gate the full outbound pass applies is applied here -- it is the same
    function, scoped to one person id: enrichment-derived org/occupation/location
    withheld (GATED_FIELDS), url_quality.is_person_profile on every url, the
    blocked-host list, url_norm canonicalisation and dedupe, the implausible
    job-value check, fill-only names and birthdays, list merges against Google's
    current values, updateMask == the body's own keys, and the outbound checkpoint.
    """
    try:
        from google_sync import load_config, push_person
    except Exception as e:  # noqa: BLE001
        log(f"  ! Google push unavailable: {str(e)[:120]}")
        return None
    try:
        if not load_config().get("writeback", {}).get("google_contacts", False):
            return None          # same gate the full sync honours
    except Exception:  # noqa: BLE001
        return None
    try:
        res = push_person(contact_id)
    except Exception as e:  # noqa: BLE001
        log(f"  ! Google push error for {name}: {str(e)[:150]}")
        return None
    if res.get("outbound_pushed"):
        log("  → Google updated")
    elif (res.get("outbound_failed") or res.get("outbound_stale")
          or res.get("outbound_rate_limited")):
        log(f"  ! Google push did not land for {name}: "
            f"failed={res.get('outbound_failed')} stale={res.get('outbound_stale')} "
            f"rate_limited={res.get('outbound_rate_limited')}")
    else:
        log("  · nothing to push to Google (no linked contact or no pushable field)")
    return res


def is_past_deadline():
    """Check if we've passed 8am ET."""
    now_et = datetime.now(ZoneInfo("America/New_York"))
    deadline = now_et.replace(hour=DEADLINE_HOUR_ET, minute=0, second=0, microsecond=0)
    if now_et.hour >= DEADLINE_HOUR_ET:
        deadline += timedelta(days=1)
    return now_et >= deadline


def hours_until_deadline():
    now_et = datetime.now(ZoneInfo("America/New_York"))
    deadline = now_et.replace(hour=DEADLINE_HOUR_ET, minute=0, second=0, microsecond=0)
    if now_et.hour >= DEADLINE_HOUR_ET:
        deadline += timedelta(days=1)
    return (deadline - now_et).total_seconds() / 3600


# ─── MAIN ───────────────────────────────────────────────────────────────────

def _curated_url_count(contact_id):
    """How many hand-entered profile urls this contact has, for ranking only."""
    if not contact_id:
        return 0
    try:
        import sqlite3
        con = sqlite3.connect(str(SQLITE_DB))
        try:
            return con.execute(
                "SELECT COUNT(*) FROM facts f "
                "JOIN edges e ON e.target_id = f.id AND e.rel_type = 'HasFact' "
                "WHERE e.source_id = ? AND f.valid_until IS NULL "
                "  AND f.source_type IN ('google_contacts','contact_record',"
                "                        'imported','linkedin_import') "
                "  AND (f.predicate LIKE 'profile_%' OR f.predicate = 'website')",
                (contact_id,)).fetchone()[0]
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return 0

# Deliberately NOT /var/lock/weave-enrichment.lock: the crontab wraps the
# nightly run in flock on that path, so taking it again from inside the
# process would make the cron job block on itself and exit immediately.
# Separate path -> the crontab guard stops cron overlapping cron, and this
# one stops every other combination.
LOCK_PATH = "/var/lock/weave-enrichment-pipeline.lock"


def acquire_pipeline_lock():
    """Exclusive, non-blocking. Returns the held file object, or None.

    The handle must stay referenced for the life of the run: if it is garbage
    collected the OS releases the lock and the guard silently stops guarding.
    """
    import fcntl
    try:
        fh = open(LOCK_PATH, "a+")
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, IOError):
        return None
    return fh


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description='Run overnight enrichment for Weave contacts with gaps.'
    )
    args = parser.parse_args()

    _lock = acquire_pipeline_lock()
    if _lock is None:
        log("Another enrichment run holds the lock; exiting rather than "
            "racing it (concurrent runs double-write facts).")
        return
    globals()["_PIPELINE_LOCK"] = _lock      # keep it held for the whole run

    session_start = datetime.now(timezone.utc)

    log("=" * 60)
    log("OVERNIGHT WEAVE ENRICHMENT STARTING")
    log(f"Hours until 8am ET deadline: {hours_until_deadline():.1f}")
    log("=" * 60)

    recent = load_progress()
    log(f"Attempt history: {len(recent)} contacts")

    contacts = get_contacts_needing_enrichment()
    log(f"Total contacts needing enrichment: {len(contacts)}")

    now = datetime.now(timezone.utc)

    _ignore_cd = os.environ.get("WEAVE_IGNORE_COOLDOWN") == "1"

    def off_cooldown(c):
        if _ignore_cd:
            return True
        prev = recent.get(c["id"])
        if prev is None:
            return True
        last_ts, had_fields = prev[0], prev[1]
        prev_version = prev[2] if len(prev) > 2 else ""
        # An attempt recorded by an older pipeline is not evidence about what
        # the CURRENT pipeline would do, whichever way it went. A failure then
        # does not mean this person cannot be found now. And a SUCCESS then is
        # not a reason to wait 90 days, because the versions that produced those
        # successes were broken: they wrote whole serialized payloads into single
        # fact values, attributed strangers' profiles to contacts by name alone,
        # and put employers on records with nothing corroborating them. Data from
        # a superseded version is not "already enriched", it is unverified.
        if prev_version != PIPELINE_VERSION:
            return True
        if had_fields:
            wait = REFRESH_ENRICHED_DAYS
        else:
            wait = _retry_days_for(prev[3] if len(prev) > 3 else 1)
        return (now - last_ts).days >= wait

    # A targeted re-run: only these contacts, by name, one per line. Used when a
    # pipeline change helps a KNOWN subset -- re-running the other 217 contacts
    # that gained no new signal is pure cost for a guaranteed identical result.
    _only_file = os.environ.get("WEAVE_ONLY_FILE", "").strip()
    _only = set()
    if _only_file and os.path.exists(_only_file):
        with open(_only_file, encoding="utf-8") as _fh:
            _only = {ln.strip() for ln in _fh if ln.strip()}
        log(f"Targeted run: {len(_only)} named contact(s) from {_only_file}")

    eligible = [c for c in contacts if off_cooldown(c)]
    if _only:
        eligible = [c for c in eligible if (c.get("name") or "").strip() in _only]
        _found = {(c.get("name") or "").strip() for c in eligible}
        _missing = _only - _found
        if _missing:
            log(f"Targeted run: {len(_missing)} named contact(s) not eligible/found: "
                f"{sorted(_missing)[:8]}")
    log(f"Off cooldown and eligible tonight: {len(eligible)} "
        f"(cooling down: {len(contacts) - len(eligible)})")

    # Overridable so a tuning loop can run small rounds; the nightly cron
    # sets nothing and keeps the original 50.
    try:
        _batch = int(os.environ.get("WEAVE_BATCH_SIZE", "200"))
    except ValueError:
        _batch = 200
    # Searchable contacts first. The SQL ordering ranks by how many columns are
    # populated, which was right when every field was an extra anchor and is wrong
    # now that an anchor is required: a contact with no email cannot be resolved
    # however rich it is, and a distinctive address with nothing else can.
    def _anchor_rank(c):
        try:
            # research_person lives in the scout skill, not on the default path;
            # without this the import fails silently and every contact ranks 0,
            # which would leave the ordering exactly as broken as before.
            _sd = str(AGENT_ROOT / "skills/ocas-scout/scripts")
            if _sd not in sys.path:
                sys.path.insert(0, _sd)
            from research_person import (_handle_is_bare_name_part,
                                         email_handle_variants)
        except Exception as _e:  # noqa: BLE001
            log(f"  anchor ranking unavailable ({str(_e)[:50]}); order unchanged")
            return 0
        em = (c.get("email") or "").strip()
        if em:
            local = em.split("@")[0]
            if email_handle_variants(em) and not _handle_is_bare_name_part(
                    local, c.get("name") or "", c.get("name_given") or "",
                    c.get("name_family") or ""):
                return 2                      # a usable handle to pivot on
        if _curated_url_count(c.get("id")):
            return 1                          # the owner's own url
        return 0                              # nothing to search from

    eligible.sort(key=_anchor_rank, reverse=True)
    _ranked = [_anchor_rank(c) for c in eligible[:max(1, _batch)]]
    log(f"Anchor mix in this batch: {_ranked.count(2)} usable email handle, "
        f"{_ranked.count(1)} curated url, {_ranked.count(0)} no anchor")
    to_process = eligible[:max(1, _batch)]
    log(f"Contacts to process this run: {len(to_process)}")

    if not to_process:
        log("No contacts to process. All done!")
        save_stats(0, 0, 0, len(recent), session_start)
        return

    enriched_count = failed_count = skipped_count = 0
    already_current_count = 0

    for i, contact in enumerate(to_process):
        if is_past_deadline():
            log("⏰ Deadline reached (8am ET). Stopping.")
            break

        name = contact["name"]
        contact_id = contact["id"]
        gaps = contact["gaps"]
        org = contact.get("org", "")

        log(f"[{i+1}/{len(to_process)}] {name} | gaps: {', '.join(gaps)} | {len(to_process) - i} remaining")

        try:
            # ── SCOUT PHASE (ocas-scout person OSINT) ──
            # The intended pipeline (contact-enrichment.plan.md): anchor on the
            # contact's email/phone, run maigret/holehe handle-pivot, and only
            # accept data when scout corroborates identity across independent
            # sources. Replaces the old inline SearXNG name-search, which
            # resolved common names to the wrong person.
            # Refuse contacts that cannot be resolved by any amount of search
            # BEFORE spending a full multi-site sweep on them: single-token
            # names and business records burned ~30s each to conclude nothing.
            ok_anchor, anchor_reason = has_sufficient_anchors(contact)
            if not ok_anchor:
                log(f"  Skipped: {anchor_reason} (no sweep attempted)")
                save_progress(contact_id, name, [], error=f"unenrichable: {anchor_reason}")
                skipped_count += 1
                continue

            res = scout_research_contact(contact, top_sites=SCOUT_TOP_SITES)
            level = res.get("identity", {}).get("level", "none")
            reason = res.get("identity", {}).get("reason", "")

            # Store ALL corroborated data onto the actual contact node + graph
            # (fill-empty scalar columns + rich facts). Gated on identity>=med.
            n_written, level, written_fields = store_scout_findings(
                contact_id, res, person_name=name, db_path=SQLITE_DB,
                min_identity="med",
            )

            pic_mode = os.environ.get("WEAVE_PIC_MODE")
            pic_url = None
            if pic_mode:
                try:
                    from weave_sqlite import WeaveDB
                    weave = WeaveDB(SQLITE_DB)
                    row = weave.execute("SELECT avatar_url FROM persons WHERE id = ?", (contact_id,))
                    avatar_url = row[0]['avatar_url'] if row else None
                    fact_rows = weave.execute(
                        "SELECT f.predicate, f.value FROM facts f JOIN edges e ON e.target_id = f.id WHERE e.source_id = ? AND e.rel_type = 'HasFact'",
                        (contact_id,)
                    )
                    urls = [r['value'] for r in fact_rows if r['predicate'].startswith('profile_') or r['predicate'] == 'website']
                    contact_for_pic = {
                        'id': contact_id,
                        'name': name,
                        'avatar_url': avatar_url,
                        'urls': urls,
                    }
                    if profile_pic is not None:
                        pic_url, score = profile_pic.enrich_profile_pic(contact_for_pic, mode=pic_mode)
                    else:
                        pic_url, score = None, 0.0
                    if pic_url:
                        log(f"  [pic] updated avatar for {name} (score {score:.2f})")
                        # Push the photo to Google Contacts
                        try:
                            from google_sync import update_contact_photo
                            res = weave.execute("SELECT google_resource_name FROM persons WHERE id = ?", (contact_id,))
                            rn = res[0]['google_resource_name'] if res else None
                            if rn:
                                if profile_pic is not None:
                                    img = profile_pic.fetch_image_bytes(pic_url)
                                else:
                                    img = None
                                if img:
                                    photo_res = update_contact_photo(rn, img)
                                    if 'error' in photo_res:
                                        log(f"  [pic] photo push failed: {photo_res['error']}")
                                    else:
                                        log(f"  [pic] photo pushed to Google")
                        except Exception as e:
                            log(f"  [pic] photo push error: {e}")
                except Exception as e:
                    log(f"  [pic] error: {e}")

            if n_written == 0 and not pic_url:
                # "Nothing written" has two opposite causes and they were counted
                # as one. A contact whose data is already on file is complete, not
                # failed: recording it with an empty field list gave it the short
                # retry cooldown and it returned to do nothing again.
                already = _live_scout_fact_count(contact_id)
                if already and _IDENTITY_RANK.get(level, 0) >= 2:
                    log(f"  ✓ Already current: identity={level}, "
                        f"{already} fact(s) already on file, nothing new to add")
                    already_current_count += 1
                    save_progress(contact_id, name, ["__already_current__"])
                else:
                    log(f"  Scout: identity={level} ({reason}); nothing written")
                    skipped_count += 1
                    save_progress(contact_id, name, [],
                                  error=f"scout_identity_{level}")
                continue

            from weave_sqlite import WeaveDB
            weave = WeaveDB(SQLITE_DB)
            _recalculate_enrichability(weave, contact_id)
            log(f"  ✓ Scout {level}: wrote {n_written} facts/fields "
                f"{sorted(set(written_fields))} "
                f"(sites={res.get('identity', {}).get('corroborating_sites', [])})")
            enriched_count += 1
            save_progress(contact_id, name, written_fields)

            # Profile picture enrichment moved earlier

            # Push this one contact right now. Batching the pushes is what was
            # rate limiting the run, and it also meant a contact enriched at
            # 23:05 did not reach Google until the next 30 were done.
            push_contact_to_google(contact_id, name)

            # Inbound still has to be a full pass: it is how the owner's own
            # edits in Google come back into weave, and it cannot be scoped to
            # one contact.
            if enriched_count % FULL_SYNC_EVERY == 0:
                log(f"  [{enriched_count} enriched so far — periodic FULL sync]")
                sync_to_google()

        except Exception as e:
            log(f"  ✗ Error: {e}")
            failed_count += 1
            save_progress(contact_id, name, [], error=str(e)[:200])

        time.sleep(0.1)

    # Final sync
    # The site gate self-extends: every run probes sites it has not seen and
    # can newly classify one as answering for any handle. Facts written BEFORE
    # that discovery stay live unless something sweeps them, so the sweep runs
    # here rather than waiting to be noticed. Measured: the blocked set grew
    # from 4 to 13 hosts over three runs, leaving 59 stale facts behind.
    _PROF = os.environ.get("HERMES_HOME",
                           os.path.join(os.path.expanduser("~"), ".hermes", "profiles", "indigo"))
    try:
        import subprocess as _sp
        _sw = _sp.run([sys.executable,
                       f"{_PROF}/skills/ocas-weave/"
                       "scripts/sweep_blocked_sites.py", "--apply"],
                      capture_output=True, text=True, timeout=300)
        for _l in (_sw.stdout or "").strip().splitlines()[-3:]:
            log(f"  site sweep: {_l}")
    except Exception as _e:  # noqa: BLE001
        log(f"  site sweep skipped: {str(_e)[:70]}")
    # Clear job-field junk by TESTING the value on both sides. The earlier
    # sweep matched a remembered string, so any drift between what weave held
    # and what google held left google's copy in place and inbound restored it.
    try:
        _jf = _sp.run([sys.executable,
                       f"{_PROF}/skills/ocas-weave/"
                       "scripts/sweep_job_fields.py", "--apply"],
                      capture_output=True, text=True, timeout=600)
        for _l in (_jf.stdout or "").strip().splitlines()[-2:]:
            log(f"  job-field sweep: {_l}")
    except Exception as _e:  # noqa: BLE001
        log(f"  job-field sweep skipped: {str(_e)[:70]}")

    # Only the push is conditional: nothing changed means nothing to send.
    if enriched_count > 0:
        log("Final Google Contacts sync...")
        sync_to_google()

    total_processed = len(load_progress())
    save_stats(enriched_count, failed_count, skipped_count, total_processed, session_start)

    log("=" * 60)
    log("SESSION COMPLETE")
    log(f"  Enriched: {enriched_count}")
    log(f"  Failed: {failed_count}")
    log(f"  Skipped: {skipped_count}")
    log(f"  Already current: {already_current_count}")
    log(f"  Total processed (all runs): {total_processed}")
    log("=" * 60)


if __name__ == "__main__":
    main()
import os
_PROF = os.environ.get("HERMES_HOME",
                       os.path.join(os.path.expanduser("~"), ".hermes", "profiles", "indigo"))
