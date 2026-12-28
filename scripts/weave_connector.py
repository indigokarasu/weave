#!/usr/bin/env python3
"""Weave as a connector: read its people from any agent, with or without Chronicle.

One record per person or company, with their details, current facts, preferences and
relationships. It only reads: the database is opened read-only. Standard library only.

From a shell (or any agent that can run a command):

    python3 scripts/weave_connector.py search '{"query": "pottery teacher"}' --options '{"db": "/path/to/weave.sqlite"}'

From Chronicle, name this file as a connector. The methods are its connector interface,
version 1: https://github.com/indigokarasu/chronicle-agent-context-and-memory/blob/main/docs/connectors.md

Options (one that isn't listed here is refused):
    db               the path of weave.sqlite; default $WEAVE_DB, else the place Weave keeps it
                     under $HERMES_HOME (~/.hermes)
    archived         true to include archived people
    skip             people or companies to leave out, by name or id: ["Pat Testley"]
    skip_tags        leave out everyone with one of these tags: ["private"]
    leave_out_facts  kinds of facts to leave out, * stands for anything; this replaces the list
                     LEAVE_OUT below, and [] leaves out nothing

Whoever is skipped is in no answer of any method, also not as someone else's relation.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date
from fnmatch import fnmatchcase
from pathlib import Path

OPTIONS = {"db", "archived", "skip", "skip_tags", "leave_out_facts"}

# What Weave and its lookup tools note about their own work. "account_on" only says that some
# site knows the mail address. Kinds that merely sound alike stay in: project_status, last_seen_in_person.
LEAVE_OUT = ("account_on", "avatar*", "chronicle_id*", "clay_id", "data_cleaned", "email_analysis*", "enrich*", "*_enriched",
             "*_enrichment", "google_etag", "google_resource_name", "merge_note", "*_score", "sync_status",
             "username")                 # it is the end of one of the links

# A card says first who someone is, then how to reach them, then the rest; links come last.
WHO, NAMES, FAMILY, KNOWS, REACH, WORK, DATES, MORE, LIKES, LINKS, GUESSES = range(11)
FIELDS = {"nickname": NAMES, "additional_names": NAMES, "honorific_suffixes": NAMES, "pronouns": NAMES, "email": REACH, "phone": REACH,
          "address": REACH, "location_city": REACH, "location_country": REACH, "occupation": WORK, "org": WORK,
          "birthday": DATES, "anniversary": DATES, "dietary_restrictions": DATES, "allergies": DATES, "notes": DATES, "website": LINKS}
FACTS = {**FIELDS, **dict.fromkeys(("relationship_to_user", "deceased"), WHO), "alias": NAMES, "also_known_as": NAMES,
         **dict.fromkeys(("spouse", "husband", "wife", "partner", "child", "son", "daughter", "parent", "mother", "father", "step_parent",
                          "sibling", "brother", "sister", "grandmother", "grandfather", "grandparent", "grandchild", "aunt", "uncle",
                          "niece", "nephew", "cousin", "relative", "family", "mother_in_law", "father_in_law", "best_friend"), FAMILY),
         **dict.fromkeys(("work_email", "email_alias", "work_phone", "phone_extension", "contact_preference", "neighborhood"), REACH),
         **dict.fromkeys(("married_since", "engagement"), DATES)}
ORDER = {kind: n for n, kind in enumerate(FACTS)}
RELATIONS = {"spouseof": "married to", "parentof": "parent of", "cousinof": "cousin of", "knows": "knows"}
SURE = 0.8                               # a link below this confidence is a tool's guess from a name or a user name
SMALL_WORDS = set("a an and are as at by do does did for from has have he her his i in is it my of on or our she that the their they to "
                  "was we what when where which who whose with you your".split())
MONTHS = ("January February March April May June July August September October November December").split()


def clean(value):
    """One line of plain text. Lists that Weave keeps as JSON become words."""
    text = " ".join(str("" if value is None else value).split())
    if text[:1] == "[" and text[-1:] == "]":
        try:
            text = ", ".join(str(x) for x in json.loads(text))
        except ValueError:
            pass
    return text


def in_words(day):
    """1980-06-02 can't be found by someone who asks about June."""
    m = re.fullmatch(r"(?:\d{4}|-)-(\d\d)-(\d\d)", day)
    return "%s (%s %d)" % (day, MONTHS[int(m[1]) - 1], int(m[2])) if m and 1 <= int(m[1]) <= 12 else day


def kind_of(name):
    return "_".join(str(name or "").lower().split()) or "fact"


def when(stamp):
    return str(stamp or "").replace(" ", "T")


def same(kind, value):
    """Two ways to write one phone number are one number."""
    return re.sub(r"\D", "", value)[-10:] or value if kind == "phone" else value.casefold()


def bare(link):
    return re.sub(r"^https?://(www\.)?", "", link, flags=re.I).rstrip("/")


def default_db():
    home = Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()
    return os.environ.get("WEAVE_DB") or str(home / "commons" / "db" / "ocas-weave" / "weave.sqlite")


class Weave:
    def __init__(self, options):
        unknown = set(options) - OPTIONS
        if unknown:                      # a misspelt "skip" must not let the private person in
            raise ValueError("unknown option: %s" % ", ".join(sorted(unknown)))
        for name in ("skip", "skip_tags", "leave_out_facts"):
            if not isinstance(options.get(name) or [], (list, tuple)) or not all(isinstance(x, str) for x in options.get(name) or []):
                raise ValueError("%s must be a list of texts" % name)
        self.path = str(Path(options.get("db") or default_db()).expanduser())
        self.archived = bool(options.get("archived"))
        self.skip = {clean(x).casefold() for x in options.get("skip") or []} - {""}
        self.skip_tags = {clean(x).casefold() for x in options.get("skip_tags") or []} - {""}
        given = options.get("leave_out_facts")
        self.leave_out = [x.strip().lower().replace(" ", "_") for x in (LEAVE_OUT if given is None else given)]
        self.kinds = {}                  # kinds seen so far, and whether they are left out

    def _db(self):
        if not os.path.isfile(self.path):
            raise FileNotFoundError("weave.sqlite is not there")
        c = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=1")
        return c

    def _have(self, c, table):
        """The columns of a table; none when the table isn't there. Older databases lack some."""
        return {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}

    def _left_out(self, kind):
        if kind not in self.kinds:
            self.kinds[kind] = any(fnmatchcase(kind_of(kind), pattern) for pattern in self.leave_out)
        return self.kinds[kind]

    def _skipped(self, c):
        """Who is left out by the options: {id: name}, with "" for a company, which others may well name."""
        tagged = set()
        if self.skip_tags and self._have(c, "book_contact_tags") and self._have(c, "book_tags"):
            tagged = {r[0] for r in c.execute("SELECT x.contact_id, t.name FROM book_contact_tags x JOIN book_tags t ON t.id = x.tag_id")
                      if clean(r[1]).casefold() in self.skip_tags}
        if not (self.skip or tagged):
            return {}
        company = "coalesce(is_company, 0)" if "is_company" in self._have(c, "persons") else "0"
        return {r[0]: "" if r[2] else clean(r[1]) for r in c.execute("SELECT id, name, %s FROM persons" % company)
                if r[0] in tagged or r[0].casefold() in self.skip or clean(r[1]).casefold() in self.skip}

    def _people(self, c, skipped, where="", params=(), tail=""):
        have = self._have(c, "persons")
        flags = [f for f in ["is_pseudo"] + ([] if self.archived else ["is_archived"]) if f in have]
        c.create_function("skipped", 1, lambda i: i in skipped)
        return c.execute("SELECT p.* FROM persons p WHERE NOT skipped(p.id)%s %s %s" % (
            "".join(" AND coalesce(p.%s, 0) = 0" % f for f in flags), where, tail), params).fetchall()

    def describe(self):
        return {"interface": 1, "name": "weave", "version": "1.1", "title": "Weave people",
                "about": "People and companies the user knows: who they are to the user, contact details, facts, preferences and relationships.",
                "record_types": ["person", "company"], "supports": ["describe", "health", "get", "search", "changes"],
                "suggest": {"cards": True}}

    def health(self):
        c = self._db()
        try:
            skipped = self._skipped(c)
            cards = self._cards(c, self._people(c, skipped), skipped)
            newest = max([r["updated"] for r, _ in cards if r["updated"]], default="")
            return {"ok": True, "records": len(cards), "as_of": newest[:10],
                    "coverage": {"without_text": sum(not r["text"] for r, _ in cards), "left_out": len(self._people(c, {})) - len(cards)}}
        finally:
            c.close()

    def _cards(self, c, people, skipped):
        """[(record, words)]: a record for each person, and the words in it without the names of its lines."""
        ids = [p["id"] for p in people]
        lines = {i: {} for i in ids}     # {(rank, kind): [value]} for each person
        seen = {p["id"]: [when(p["record_time"]), when(p["book_updated_at"] if "book_updated_at" in p.keys() else "")] for p in people}
        # someone skipped may also stand in a free text about somebody else
        hidden = [re.compile(r"(?<!\w)%s(?!\w)" % re.escape(n), re.I if " " in n else 0) for n in set(skipped.values()) if n]

        def tells(text, flags=0):
            return any(h.search(text) or flags and re.search(h.pattern, text, flags) for h in hidden)

        def add(pid, rank, kind, value, at=""):
            value = clean(value)
            if pid not in lines or not value or self._left_out(kind):
                return
            if tells(value) or tells(kind.replace("_", " "), re.I):
                return
            values = lines[pid].setdefault((rank, kind), [])
            if not any(same(kind, value) == same(kind, v) for v in values):
                values.append(value)
            seen[pid].append(when(at))

        def rows(sql):                   # sql has one place for the ids; SQLite takes 999 of them at a time
            for i in range(0, len(ids), 900):
                part = ids[i:i + 900]
                yield from c.execute(sql % ",".join("?" * len(part)), part)

        for p in people:
            have = p.keys()
            if "is_deceased" in have and p["is_deceased"]:
                add(p["id"], WHO, "deceased", "deceased")
            for f, rank in FIELDS.items():
                if f in have and not self._left_out(f):
                    add(p["id"], rank, "link" if rank == LINKS else f, p[f])
        self._book(c, rows, add)

        have = self._have(c, "facts")
        c.create_function("left_out", 1, self._left_out)
        current = " AND NOT left_out(f.predicate)" + (" AND f.superseded_by IS NULL" if "superseded_by" in have else "")
        if "valid_until" in have:
            current += " AND (f.valid_until IS NULL OR f.valid_until >= '%s')" % date.today().isoformat()
        sure = "coalesce(f.confidence, 1)" if "confidence" in have else "1"
        for pid, name, value, at, confidence in rows(
                "SELECT e.source_id, f.predicate, f.value, f.record_time, " + sure + " FROM edges e JOIN facts f ON f.id = e.target_id "
                "WHERE e.rel_type = 'HasFact' AND e.source_id IN (%s)" + current +
                " ORDER BY " + sure + " DESC, f.predicate, f.record_time DESC, f.id"):
            kind = kind_of(name)
            if FACTS.get(kind) == LINKS or kind.startswith("profile_"):
                add(pid, *((LINKS, "link") if confidence >= SURE else (GUESSES, "unconfirmed_links")), value, at)
            else:
                add(pid, FACTS.get(kind, DATES if kind.endswith("_anniversary") else MORE), kind, value, at)
        for pid, category, valence, value, at in rows(
                "SELECT e.source_id, q.category, q.valence, q.value, q.record_time FROM edges e JOIN preferences q ON q.id = e.target_id "
                "WHERE e.rel_type = 'HasPreference' AND e.source_id IN (%s) ORDER BY q.category, q.id"):
            add(pid, LIKES, "%s_(%s)" % (valence, category), value, at)
        known = self._relations(rows, skipped, tells, add)

        out = []
        for p in people:
            i, source = p["id"], clean("%s %s" % (p["source_type"] or "", p["source_ref"] or ""))
            text, words = self._text(lines[i], known.get(i, {}))
            out.append(({"id": i, "type": "company" if "is_company" in p.keys() and p["is_company"] else "person",
                         "title": p["name"], "text": text, "updated": max(seen[i]) or None,
                         "source_ref": None if tells(source) else source or None}, words))
        return out

    def _book(self, c, rows, add):
        """The tables of the address book on top of Weave, where someone can have several of each."""
        def each(table, *columns):
            have = self._have(c, table)
            if "contact_id" not in have:
                return
            order = ", ".join(x for x in ("is_primary DESC", "position", "id") if x.split()[0] in have) or "1"
            for r in rows("SELECT contact_id, %s FROM %s WHERE contact_id IN (%%s) ORDER BY %s" % (
                    ", ".join(x if x in have else "NULL" for x in columns), table, order)):
                yield r[0], [clean(x) for x in r[1:]]
        for table, kind in (("book_emails", "email"), ("book_phones", "phone")):
            for pid, (value, _label) in each(table, "value", "label"):
                add(pid, REACH, kind, value)
        for pid, (formatted, *parts) in each("book_addresses", "formatted", "street", "locality", "region", "postal_code", "country"):
            add(pid, REACH, "address", formatted or ", ".join(x for x in parts if x))
        for pid, (name, title, department) in each("book_orgs", "name", "title", "department"):
            add(pid, WORK, "org", name)
            add(pid, WORK, "occupation", ", ".join(x for x in (title, department) if x))
        for pid, (label, value, now) in each("book_significant_dates", "label", "value", "is_current"):
            if now != "0":
                add(pid, DATES, kind_of(label or "date"), value)
        for pid, (name, *about, notes) in each("book_pets", "name", "type", "breed", "age", "notes"):
            about = ", ".join(x for x in about if x)
            add(pid, DATES, "pet", (name + (" (%s)" % about if about else "") + (": " + notes if notes else "")).strip())

    def _relations(self, rows, skipped, tells, add):
        """Family through add, and {id: {how they know each other: [name]}} for the others."""
        known, sql = {}, ("SELECT e.%s, e.%s, e.rel_type, o.name, e.context, e.record_time FROM edges e JOIN persons o ON o.id = e.%s "
                          "WHERE e.rel_type NOT IN ('HasFact', 'HasPreference', 'SUPPRESSED') AND e.%s IN (%%s) ORDER BY o.name, e.id")
        for side, other in (("source_id", "target_id"), ("target_id", "source_id")):
            for pid, oid, rel, name, context, at in rows(sql % (side, other, other, side)):
                if oid in skipped or oid == pid:
                    continue
                name, context, kind = clean(name), clean(context), RELATIONS.get(rel.lower(), rel)
                if tells(context):
                    context = ""
                if context[:1] == "{":   # {"type": "Sister"}: the other one is this one's sister
                    try:
                        type_ = clean(json.loads(context).get("type")).lower()
                    except (ValueError, AttributeError):
                        type_ = ""
                    kind, context = type_ or kind, ""
                    if type_ and side == "target_id":
                        kind += " of"
                elif kind == "parent of" and side == "target_id":
                    kind = "child of"
                if kind == "knows":
                    names = known.setdefault(pid, {}).setdefault(context, [])
                    if name not in names:
                        names.append(name)
                    add(pid, KNOWS, "knows", name, at)
                else:
                    add(pid, FAMILY, kind.replace(" ", "_"), name + (" (%s)" % context if context else ""), at)
        return known

    def _text(self, lines, known):
        said, text, words = set(), [], []
        for (rank, kind), values in sorted(lines.items(), key=lambda x: (x[0][0], ORDER.get(x[0][1], len(ORDER)))):
            label = kind.replace("_", " ")
            if rank in (LINKS, GUESSES):
                values = [v for v in dict.fromkeys(bare(v) for v in values) if v.casefold() not in said and not said.add(v.casefold())]
                if values:
                    text.append("%s: %s" % ("links" if rank == LINKS else "unconfirmed links, may be someone else's", ", ".join(values)))
            elif rank == KNOWS:
                # everyone met in the same way stands in one line
                for context, names in known.items():
                    names = [n for n in names if n in values]
                    if names:
                        text.append("knows %s%s" % (", ".join(names), " (%s)" % context if context else ""))
                        words.append(context)
            elif rank == FAMILY and kind not in FACTS:
                text += ["%s %s" % (label, v) for v in values]
                words.append(label)
            else:
                # "Fakeville" adds nothing to "Fakeville, CA", nor does a fact that a line above has said already
                values = [v for v in values if not any(v != w and v.casefold() in w.casefold().split(", ") for w in values)
                          and not (rank == MORE and v.casefold() in said)]
                said |= {v.casefold() for v in values}
                values = [in_words(v) for v in values] if rank == DATES else values
                text += [v if v == kind else "%s: %s" % (label, v) for v in values]
            words += values
        return "\n".join(text), " ".join(words)

    def _records(self, where="", params=(), tail=""):
        c = self._db()
        try:
            skipped = self._skipped(c)
            return self._cards(c, self._people(c, skipped, where, params, tail), skipped)
        finally:
            c.close()

    def get(self, id):
        return next((r for r, _ in self._records("AND p.id = ?", (id,))), None)

    def search(self, query, limit=20, type=None):
        """Looks in what a card shows and nowhere else: a word in the name counts most."""
        words = [w for w in re.findall(r"\w+", str(query).lower()) if len(w) > 1]
        words = ([w for w in words if w not in SMALL_WORDS] or words)[:8]
        found = []
        for r, said in self._records() if words and type in (None, "", "person", "company") else []:
            name, said = r["title"].lower(), said.lower()
            score = sum(3 * (w in name) + (w in said) for w in words)
            if score and type in (None, "", r["type"]):
                found.append((-score, r["title"], r["id"], r))
        return [x[3] for x in sorted(found, key=lambda x: x[:3])[:max(int(limit), 0)]]

    def changes(self, since=None, limit=100):
        """Always everyone: facts are corrected and removed in place, and nothing in the file says which."""
        got = [r for r, _ in self._records("AND p.id > ?", (since or "",), "ORDER BY p.id LIMIT %d" % (int(limit) + 1))]
        more, got = len(got) > limit, got[:limit]
        return {"records": got, "more": more, "next": got[-1]["id"] if more else None, "full": True}


def connector(options):
    return Weave(options)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read Weave's people as JSON. It never changes them.")
    ap.add_argument("method", choices=["describe", "health", "get", "search", "changes"])
    ap.add_argument("arguments", nargs="?", default="{}", help='a JSON object, such as {"query": "..."}, {"id": "..."} or {"since": "..."}')
    ap.add_argument("--options", default="{}", help='a JSON object, such as {"db": "/path/to/weave.sqlite"}')
    a = ap.parse_args(argv)
    try:
        out = getattr(connector(json.loads(a.options)), a.method)(**json.loads(a.arguments))
    except (OSError, ValueError, TypeError, sqlite3.Error) as e:
        print("error: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
