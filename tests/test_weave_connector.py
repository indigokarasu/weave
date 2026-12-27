"""The connector: what it returns, that it only reads, and that it keeps to Chronicle's interface.

The people are made up. The last test needs a copy of the Chronicle repository, named in
CHRONICLE_REPO, and is skipped without one: Weave itself does not need Chronicle.
"""
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
if SCRIPTS not in sys.path:
    sys.path.insert(0, SCRIPTS)

import weave_connector  # noqa: E402

PEOPLE = [("a1", "Pat Testley", "pat@example.com", "Exampleton", "potter", "Fake Kiln Co"),
          ("a2", "Robin Samplewood", None, "Fakeville", "beekeeper", None),
          ("a3", "Kim Mockford", "kim@example.org", "Fakeville", "librarian", "Fakeville Library"),
          ("a4", "Old Entry", None, None, None, None)]


class Base(unittest.TestCase):
    def setUp(self):
        from weave_sqlite import WeaveDB
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "weave.sqlite")
        db = WeaveDB(self.path)
        put = db.execute_write
        for i, name, email, city, job, org in PEOPLE:
            put("INSERT INTO persons(id,name,email,location_city,occupation,org,source_type,source_ref,record_time) "
                "VALUES(?,?,?,?,?,?,'direct','made up','2026-01-02 10:00:00')", (i, name, email, city, job, org))
        for i, who, predicate, value, at in (("f1", "a1", "website", "https://pat.example.com", "2026-03-04 09:00:00"),
                                             ("f2", "a1", "enrichment_score", "0.7", "2026-09-09 09:00:00"),
                                             ("f3", "a2", "note", "Sells heather honey at the fair", "2026-02-02 09:00:00")):
            put("INSERT INTO facts(id,predicate,value,record_time) VALUES(?,?,?,?)", (i, predicate, value, at))
            put("INSERT INTO edges(id,source_id,target_id,rel_type) VALUES(?,?,?,'HasFact')", ("e" + i, who, i))
        put("INSERT INTO preferences(id,category,value) VALUES('q1','food','oolong tea')")
        put("INSERT INTO edges(id,source_id,target_id,rel_type) VALUES('eq1','a1','q1','HasPreference')")
        put("INSERT INTO edges(id,source_id,target_id,rel_type,context) VALUES('k1','a1','a2','Knows','cousin')")
        put("INSERT INTO edges(id,source_id,target_id,rel_type) VALUES('k2','a1','a3','ParentOf')")
        self.db = db
        self.weave = weave_connector.connector({"db": self.path})

    def find(self, query, **kw):
        return [r["title"] for r in self.weave.search(query, **kw)]


class TestConnector(Base):
    def test_a_person_with_everything_about_them(self):
        r = self.weave.get("a1")
        self.assertEqual((r["type"], r["title"], r["source_ref"]), ("person", "Pat Testley", "direct made up"))
        self.assertEqual(r["text"].splitlines(), [
            "occupation: potter", "org: Fake Kiln Co", "email: pat@example.com", "location city: Exampleton",
            "website: https://pat.example.com", "like (food): oolong tea", "parent of Kim Mockford", "knows Robin Samplewood (cousin)"])
        self.assertIn("child of Pat Testley", self.weave.get("a3")["text"])
        self.assertNotIn("score", r["text"])
        self.assertIsNone(self.weave.get("nobody"))

    def test_search_puts_a_name_before_a_mention(self):
        self.assertEqual(self.find("Samplewood"), ["Robin Samplewood"])
        self.assertEqual(self.find("honey"), ["Robin Samplewood"])
        self.assertEqual(self.find("oolong"), ["Pat Testley"])
        self.assertEqual(sorted(self.find("fakeville")), ["Kim Mockford", "Robin Samplewood"])
        self.assertEqual(self.find("fakeville", limit=1), ["Kim Mockford"])
        self.assertEqual(self.find("'; DROP TABLE persons; --"), [])
        self.assertEqual(self.find("Pat", type="company"), [] if "is_company" in self.columns() else self.find("Pat"))

    def columns(self):
        return {r["name"] for r in self.db.execute("PRAGMA table_info(persons)")}

    def test_flags_of_a_newer_database(self):
        have = self.columns()
        for col in ("is_archived", "is_pseudo", "is_company"):
            if col not in have:
                self.db.execute_write("ALTER TABLE persons ADD COLUMN %s INTEGER DEFAULT 0" % col)
        for col in ("superseded_by", "valid_until"):
            if col not in {r["name"] for r in self.db.execute("PRAGMA table_info(facts)")}:
                self.db.execute_write("ALTER TABLE facts ADD COLUMN %s TEXT" % col)
        self.db.execute_write("UPDATE persons SET is_archived = 1 WHERE id = 'a4'")
        self.db.execute_write("UPDATE persons SET is_company = 1 WHERE id = 'a3'")
        self.db.execute_write("UPDATE facts SET superseded_by = 'f9' WHERE id = 'f1'")
        self.assertEqual(self.find("entry"), [])
        self.assertIsNone(self.weave.get("a4"))
        self.assertEqual(weave_connector.connector({"db": self.path, "archived": True}).get("a4")["title"], "Old Entry")
        self.assertEqual(self.find("fakeville", type="company"), ["Kim Mockford"])
        self.assertEqual(self.find("fakeville", type="person"), ["Robin Samplewood"])
        self.assertNotIn("website", self.weave.get("a1")["text"])

    def test_paging(self):
        first = self.weave.changes(limit=3)
        self.assertEqual((len(first["records"]), first["more"], first["full"]), (3, True, True))
        last = self.weave.changes(first["next"], 3)
        self.assertEqual(([r["id"] for r in last["records"]], last["more"]), (["a4"], False))

    def test_it_only_reads(self):
        def print_of():
            with open(self.path, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        before = print_of()
        for call in (self.weave.describe, self.weave.health, self.weave.changes, lambda: self.weave.search("pat")):
            call()
        self.assertEqual(print_of(), before)
        c = self.weave._db()
        self.addCleanup(c.close)
        with self.assertRaises(Exception):
            c.execute("DELETE FROM persons")

    def test_from_a_shell(self):
        opts = ["--options", json.dumps({"db": self.path})]
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(weave_connector.main(["search", '{"query": "honey"}', *opts]), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["id"], "a2")
        with redirect_stderr(io.StringIO()):
            self.assertEqual(weave_connector.main(["health", "--options", '{"db": "/nonexistent/weave.sqlite"}']), 1)

    def test_the_default_place(self):
        old = {k: os.environ.pop(k, None) for k in ("WEAVE_DB", "HERMES_HOME")}
        try:
            os.environ["HERMES_HOME"] = "/somewhere"
            self.assertEqual(weave_connector.default_db(), "/somewhere/commons/db/ocas-weave/weave.sqlite")
            os.environ["WEAVE_DB"] = "/elsewhere/w.sqlite"
            self.assertEqual(weave_connector.default_db(), "/elsewhere/w.sqlite")
        finally:
            for k, v in old.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v


class TestInterface(Base):
    def test_it_conforms(self):
        repo = os.environ.get("CHRONICLE_REPO", "")
        if not os.path.isfile(os.path.join(repo, "engine", "conformance.py")):
            self.skipTest("set CHRONICLE_REPO to a copy of the Chronicle repository to run this")
        sys.path.insert(0, repo)
        self.addCleanup(sys.path.remove, repo)
        from engine.conformance import check
        self.assertEqual(check(weave_connector.connector, {"db": self.path}), [])


if __name__ == "__main__":
    unittest.main()
