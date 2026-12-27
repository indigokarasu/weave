#!/usr/bin/env python3
"""Weave as a connector: read its people from any agent, with or without Chronicle.

One record per person or company, with their details, current facts, preferences and
relationships. It only reads: the database is opened read-only. Standard library only.

From a shell (or any agent that can run a command):

    python3 scripts/weave_connector.py search '{"query": "pottery teacher"}' --options '{"db": "/path/to/weave.sqlite"}'

From Chronicle, name this file as a connector. The methods are its connector interface,
version 1: https://github.com/indigokarasu/chronicle-agent-context-and-memory/blob/main/docs/connectors.md

Options:
    db        the path of weave.sqlite; default $WEAVE_DB, else the place Weave keeps it
              under $HERMES_HOME (~/.hermes)
    archived  true to include archived people
"""
import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

FIELDS = ("nickname", "pronouns", "occupation", "org", "email", "phone", "location_city", "location_country", "birthday",
          "anniversary", "dietary_restrictions", "allergies", "website", "notes")
# facts Weave keeps for its own work, not about the person
BOOKKEEPING = re.compile(r"(_score|_status|_enriched)$|^(enrich|avatar|email_analysis)")
RELATIONS = {"spouseof": "married to", "parentof": "parent of", "cousinof": "cousin of"}


def default_db():
    home = Path(os.environ.get("HERMES_HOME") or "~/.hermes").expanduser()
    return os.environ.get("WEAVE_DB") or str(home / "commons" / "db" / "ocas-weave" / "weave.sqlite")


class Weave:
    def __init__(self, options):
        self.path = str(Path(options.get("db") or default_db()).expanduser())
        self.archived = bool(options.get("archived"))

    def _db(self):
        if not os.path.isfile(self.path):
            raise FileNotFoundError("weave.sqlite is not there")
        c = sqlite3.connect(Path(self.path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=1")
        return c

    def _have(self, c, table):
        return {r[1] for r in c.execute("PRAGMA table_info(%s)" % table)}

    def _visible(self, c):
        """Older databases lack the flag columns, so only the ones that exist are asked."""
        have = self._have(c, "persons")
        flags = [f for f in ["is_pseudo"] + ([] if self.archived else ["is_archived"]) if f in have]
        return "".join(" AND coalesce(p.%s, 0) = 0" % f for f in flags)

    def describe(self):
        return {"interface": 1, "name": "weave", "version": "1.0", "title": "Weave people",
                "about": "People and companies the user knows: contact details, facts, preferences and relationships.",
                "record_types": ["person", "company"], "supports": ["describe", "health", "get", "search", "changes"]}

    def health(self):
        c = self._db()
        try:
            n, at = c.execute("SELECT count(*), max(record_time) FROM persons p WHERE 1=1" + self._visible(c)).fetchone()
            return {"ok": True, "records": n, "as_of": (at or "")[:10]}
        finally:
            c.close()

    def _records(self, c, people):
        ids = [p["id"] for p in people]
        if not ids:
            return []
        marks, lines, seen = ",".join("?" * len(ids)), {i: [] for i in ids}, {p["id"]: p["record_time"] or "" for p in people}

        def add(pid, text, at):
            if text not in lines[pid]:
                lines[pid].append(text)
            seen[pid] = max(seen[pid], at or "")
        have = self._have(c, "facts")
        current = "" if "superseded_by" not in have else " AND f.superseded_by IS NULL"
        if "valid_until" in have:
            current += " AND (f.valid_until IS NULL OR f.valid_until >= '%s')" % date.today().isoformat()
        for r in c.execute("SELECT e.source_id, f.predicate, f.value, f.record_time FROM edges e JOIN facts f ON f.id = e.target_id "
                           "WHERE e.rel_type = 'HasFact' AND e.source_id IN (%s)%s ORDER BY f.predicate, f.record_time DESC, f.id"
                           % (marks, current), ids):
            if not BOOKKEEPING.search(r[1]):
                add(r[0], "%s: %s" % (r[1].replace("_", " "), " ".join(str(r[2]).split())), r[3])
        for r in c.execute("SELECT e.source_id, q.valence, q.category, q.value, q.record_time FROM edges e "
                           "JOIN preferences q ON q.id = e.target_id WHERE e.rel_type = 'HasPreference' AND e.source_id IN (%s) "
                           "ORDER BY q.category, q.id" % marks, ids):
            add(r[0], "%s (%s): %s" % (r[1], r[2], " ".join(str(r[3]).split())), r[4])
        for side, other in (("source_id", "target_id"), ("target_id", "source_id")):
            for r in c.execute("SELECT e.%s, e.rel_type, o.name, e.context, e.record_time FROM edges e JOIN persons o ON o.id = e.%s "
                               "WHERE e.rel_type NOT IN ('HasFact', 'HasPreference', 'SUPPRESSED') AND e.%s IN (%s) ORDER BY o.name, e.id"
                               % (side, other, side, marks), ids):
                kind = r[1].lower()
                says = RELATIONS.get(kind, "knows" if kind == "knows" else r[1])
                if side == "target_id" and kind == "parentof":
                    says = "child of"
                add(r[0], "%s %s%s" % (says, r[2], " (%s)" % r[3] if r[3] else ""), r[4])
        out = []
        for p in people:
            have = p.keys()
            own = ["%s: %s" % (f.replace("_", " "), " ".join(str(p[f]).split())) for f in FIELDS
                   if f in have and p[f] not in (None, "", "[]")]
            known = {x.lower() for x in own}
            out.append({"id": p["id"], "type": "company" if "is_company" in have and p["is_company"] else "person",
                        "title": p["name"], "text": "\n".join(own + [x for x in lines[p["id"]] if x.lower() not in known]),
                        "updated": seen[p["id"]].replace(" ", "T") or None,
                        "source_ref": ("%s %s" % (p["source_type"] or "", p["source_ref"] or "")).strip() or None})
        return out

    def _people(self, where="", params=(), tail=""):
        c = self._db()
        try:
            return self._records(c, c.execute("SELECT p.* FROM persons p WHERE 1=1%s %s %s" % (
                self._visible(c), where, tail), params).fetchall())
        finally:
            c.close()

    def get(self, id):
        return next(iter(self._people("AND p.id = ?", (id,))), None)

    def search(self, query, limit=20, type=None):
        words = [w for w in re.findall(r"\w+", str(query).lower()) if len(w) > 1][:8]
        if not words or type not in (None, "", "person", "company"):
            return []
        c = self._db()
        try:
            cols = " || ' ' || ".join("coalesce(p.%s, '')" % f for f in ("name", *FIELDS) if f == "name" or f in self._have(c, "persons"))
            score, params = [], []
            for w in words:              # a word in the name counts most, then the person's fields, then a fact or preference
                score.append("3 * (instr(lower(p.name), ?) > 0) + (instr(lower(%s), ?) > 0) + EXISTS(SELECT 1 FROM edges e "
                             "LEFT JOIN facts f ON f.id = e.target_id LEFT JOIN preferences q ON q.id = e.target_id "
                             "WHERE e.source_id = p.id AND instr(lower(coalesce(f.value, q.value, '')), ?) > 0)" % cols)
                params += [w, w, w]
            company = "" if not type or "is_company" not in self._have(c, "persons") else \
                " AND coalesce(p.is_company, 0) = %d" % (type == "company")
            rows = c.execute("SELECT * FROM (SELECT p.*, %s AS score FROM persons p WHERE 1=1%s%s) WHERE score > 0 "
                             "ORDER BY score DESC, name LIMIT ?" % (" + ".join(score), self._visible(c), company),
                             (*params, int(limit))).fetchall()
            return self._records(c, rows)
        finally:
            c.close()

    def changes(self, since=None, limit=100):
        """Always everyone: facts are corrected and removed in place, and nothing in the file says which."""
        got = self._people("AND p.id > ?", (since or "",), "ORDER BY p.id LIMIT %d" % (int(limit) + 1))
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
