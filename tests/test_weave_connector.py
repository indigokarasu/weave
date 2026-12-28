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

    def fact(self, who, predicate, value, confidence=0.9):
        n = self.db.execute("SELECT count(*) AS n FROM facts")[0]["n"]
        self.db.execute_write("INSERT INTO facts(id,predicate,value,confidence,record_time) VALUES(?,?,?,?,'2026-03-01 09:00:00')",
                              ("g%d" % n, predicate, value, confidence))
        self.db.execute_write("INSERT INTO edges(id,source_id,target_id,rel_type) VALUES(?,?,?,'HasFact')", ("eg%d" % n, who, "g%d" % n))

    def lines(self, who, **options):
        return weave_connector.connector({"db": self.path, **options}).get(who)["text"].splitlines()

    def find(self, query, **kw):
        return [r["title"] for r in self.weave.search(query, **kw)]


class TestConnector(Base):
    def test_a_person_with_everything_about_them(self):
        r = self.weave.get("a1")
        self.assertEqual((r["type"], r["title"], r["source_ref"]), ("person", "Pat Testley", "direct made up"))
        self.assertEqual(r["text"].splitlines(), [
            "parent of Kim Mockford", "knows Robin Samplewood (cousin)", "email: pat@example.com", "location city: Exampleton",
            "occupation: potter", "org: Fake Kiln Co", "like (food): oolong tea", "links: pat.example.com"])
        self.assertIn("child of Pat Testley", self.weave.get("a3")["text"])
        self.assertNotIn("score", r["text"])
        self.assertIsNone(self.weave.get("nobody"))

    def test_search_puts_a_name_before_a_mention(self):
        self.assertEqual(self.find("Samplewood"), ["Robin Samplewood", "Pat Testley"])
        self.assertEqual(self.find("honey"), ["Robin Samplewood"])
        self.assertEqual(self.find("oolong"), ["Pat Testley"])
        self.assertEqual(sorted(self.find("fakeville")), ["Kim Mockford", "Robin Samplewood"])
        self.assertEqual(self.find("fakeville", limit=1), ["Kim Mockford"])
        self.assertEqual(self.find("'; DROP TABLE persons; --"), [])
        self.assertEqual(self.find("Pat", type="company"), [])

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


class TestCards(Base):
    """What a card says, and in which order."""

    def test_notes_of_the_lookup_tools_stay_out(self):
        for predicate, value in (("account_on", "shop.example.com"), ("username", "robinsample"), ("enrichment_status", "done"),
                                 ("last_scout_enrichment", "2026-01-01"), ("data_cleaned", "yes"), ("Completeness Score", "0.4")):
            self.fact("a2", predicate, value)
        self.assertEqual(self.lines("a2"), ["knows Pat Testley (cousin)", "location city: Fakeville", "occupation: beekeeper",
                                            "note: Sells heather honey at the fair"])
        self.assertEqual(self.find("shop"), [])
        self.assertIn("account on: shop.example.com", self.lines("a2", leave_out_facts=["username"]))

    def test_a_fact_that_only_sounds_like_one_stays(self):
        kept = {"project_status": "Hives moved to the hill", "last_seen_in_person": "At the fair in May", "contact_type": "vendor",
                "scout_verification_note": "Runs the bee club", "mentioned_in": "The Fakeville Gazette"}
        for predicate, value in kept.items():
            self.fact("a2", predicate, value)
        for predicate, value in kept.items():
            self.assertIn("%s: %s" % (predicate.replace("_", " "), value), self.lines("a2"))

    def test_who_comes_first_and_links_last(self):
        self.fact("a1", "profile_photos", "https://www.photos.example/patt")
        self.fact("a1", "profile_chess", "https://chess.example/pat", 0.6)
        self.fact("a1", "profile_website", "http://pat.example.com/", 0.6)
        self.fact("a1", "history_with_user", "Met at a kiln opening")
        self.fact("a1", "relationship_to_user", "Friend; teaches pottery")
        self.fact("a1", "spouse", "Lee Testley")
        got = self.lines("a1")
        self.assertEqual(got[:3], ["relationship to user: Friend; teaches pottery", "spouse: Lee Testley", "parent of Kim Mockford"])
        self.assertEqual(got[-3:], ["like (food): oolong tea", "links: photos.example/patt, pat.example.com",
                                    "unconfirmed links, may be someone else's: chess.example/pat"])
        self.assertLess(got.index("email: pat@example.com"), got.index("history with user: Met at a kiln opening"))
        self.assertNotIn("chess", "".join(self.lines("a1", leave_out_facts=["unconfirmed links"])))
        self.assertFalse([x for x in self.lines("a1", leave_out_facts=["profile_*", "website"]) if "links" in x])

    def test_a_thing_is_said_once(self):
        self.fact("a1", "location_city", "Exampleton, CA")
        self.fact("a1", "email", "PAT@example.com")
        self.fact("a1", "works_at", "Fake Kiln Co")
        text = "\n".join(self.lines("a1"))
        self.assertIn("location city: Exampleton, CA", text)
        self.assertEqual([text.count(x) for x in ("location city", "email", "Fake Kiln Co")], [1, 1, 1])

    def test_relations(self):
        put = self.db.execute_write
        put("INSERT INTO edges(id,source_id,target_id,rel_type,context) VALUES('k3','a2','a3','KNOWS','{\"type\": \"Sister\", \"name\": null}')")
        put("INSERT INTO edges(id,source_id,target_id,rel_type,context) VALUES('k4','a1','a4','Knows','cousin')")
        self.assertIn("sister: Kim Mockford", self.lines("a2"))
        self.assertIn("sister of Robin Samplewood", self.lines("a3"))
        self.assertIn("knows Old Entry, Robin Samplewood (cousin)", self.lines("a1"))

    def test_a_birthday_can_be_found_by_its_month(self):
        self.fact("a2", "birthday", "1980-06-02")
        self.fact("a3", "birthday", "--03-09")
        self.assertIn("birthday: 1980-06-02 (June 2)", self.lines("a2"))
        self.assertIn("birthday: --03-09 (March 9)", self.lines("a3"))
        self.assertEqual(self.find("june birthday"), ["Robin Samplewood"])
        self.fact("a3", "book_club_anniversary", "2012-04-07")
        self.assertIn("book club anniversary: 2012-04-07 (April 7)", self.lines("a3"))

    def test_the_address_book(self):
        """Without its tables nothing is missing, with them everything in them is on the card."""
        have = {r["name"] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertFalse([t for t in have if t.startswith("book_")])
        put = self.db.execute_write
        for sql in ("book_emails(id TEXT, contact_id TEXT, value TEXT, label TEXT, is_primary INTEGER, position INTEGER)",
                    "book_phones(id TEXT, contact_id TEXT, value TEXT, label TEXT, is_primary INTEGER, position INTEGER)",
                    "book_addresses(id TEXT, contact_id TEXT, formatted TEXT, street TEXT, locality TEXT, region TEXT, postal_code TEXT, country TEXT)",
                    "book_orgs(id TEXT, contact_id TEXT, name TEXT, title TEXT, department TEXT)",
                    "book_significant_dates(id TEXT, contact_id TEXT, label TEXT, value TEXT, is_current INTEGER)",
                    "book_pets(contact_id TEXT, name TEXT, type TEXT, notes TEXT)"):
            put("CREATE TABLE " + sql)
        put("INSERT INTO book_emails VALUES('1','a2','second@example.org',NULL,0,1), ('2','a2','robin@example.org',NULL,1,2)")
        put("INSERT INTO book_phones VALUES('1','a2','+1 202-555-0101','cell',1,0), ('2','a2','(202) 555-0101',NULL,0,1)")
        put("INSERT INTO book_addresses VALUES('1','a2','1 Example Lane, Fakeville',NULL,NULL,NULL,NULL,NULL), "
            "('2','a2',NULL,'2 Hive Road','Fakeville',NULL,'00000','')")
        put("INSERT INTO book_orgs VALUES('1','a2','Fakeville Bee Club','Chair','Honey')")
        put("INSERT INTO book_significant_dates VALUES('1','a2','First hive','2011-06-02',1), ('2','a2','Old date','2001-01-01',0)")
        put("INSERT INTO book_pets VALUES('a2','Biscuit','dog','afraid of bees')")
        self.assertEqual(self.lines("a2"), [
            "knows Pat Testley (cousin)", "email: robin@example.org", "email: second@example.org", "phone: +1 202-555-0101",
            "address: 1 Example Lane, Fakeville", "address: 2 Hive Road, Fakeville, 00000", "location city: Fakeville",
            "occupation: beekeeper", "occupation: Chair, Honey", "org: Fakeville Bee Club", "first hive: 2011-06-02 (June 2)",
            "pet: Biscuit (dog): afraid of bees", "note: Sells heather honey at the fair"])
        self.assertEqual(self.find("hive road"), ["Robin Samplewood"])
        self.assertEqual(self.find("biscuit"), ["Robin Samplewood"])

    def test_questions(self):
        """Made-up questions, each with the card that has to come first."""
        self.fact("a3", "relationship_to_user", "Neighbor from Fakeville")
        self.fact("a2", "project_status", "Building a barn")
        for question, first in (("Who is the potter in Exampleton?", "Pat Testley"), ("Who sells honey?", "Robin Samplewood"),
                                ("Which neighbor works at the library?", "Kim Mockford"), ("What tea does Pat like?", "Pat Testley"),
                                ("Who is building a barn?", "Robin Samplewood"), ("What is Kim's email?", "Kim Mockford")):
            self.assertEqual(self.find(question)[0], first, question)


class TestLeavingOut(Base):
    def everything(self, **options):
        w = weave_connector.connector({"db": self.path, **options})
        found = [r for q in ("Robin", "Samplewood", "honey", "cousin", "beekeeper", "Fakeville", "Pat", "Kim") for r in w.search(q)]
        return w, json.dumps([w.changes()["records"], found, [w.get(p[0]) for p in PEOPLE]])

    def test_a_skipped_person_is_nowhere(self):
        self.fact("a1", "note", "Went to the fair with robin samplewood")
        self.fact("a3", "neighbor", "Robin Samplewood")
        self.db.execute_write("INSERT INTO edges(id,source_id,target_id,rel_type,context) VALUES('k5','a1','a4','Knows','through Robin Samplewood')")
        self.db.execute_write("UPDATE persons SET source_ref = 'asked Robin Samplewood' WHERE id = 'a3'")
        self.assertIn("Samplewood", self.everything()[1])
        for skip in ("Robin Samplewood", "robin  samplewood", "a2"):
            w, said = self.everything(skip=[skip])
            self.assertNotIn("samplewood", said.lower())
            self.assertNotIn("honey", said)
            self.assertIsNone(w.get("a2"))
            self.assertEqual(w.health()["records"], 3)
            self.assertEqual(w.health()["coverage"]["left_out"], 1)
            self.assertIn("knows Old Entry", w.get("a1")["text"])

    def test_a_single_name(self):
        self.db.execute_write("UPDATE persons SET name = 'Rose' WHERE id = 'a2'")
        self.fact("a1", "child", "Rose (born in May)")
        self.fact("a1", "history_with_rose", "Shared a stall")
        self.fact("a1", "hobby", "growing a rose hedge")
        text = "\n".join(self.lines("a1", skip=["Rose"]))
        self.assertNotIn("Rose", text)
        self.assertNotIn("stall", text)
        self.assertIn("rose hedge", text)

    def test_a_skipped_company_is_still_where_people_work(self):
        if "is_company" not in {r["name"] for r in self.db.execute("PRAGMA table_info(persons)")}:
            self.db.execute_write("ALTER TABLE persons ADD COLUMN is_company INTEGER DEFAULT 0")
        self.db.execute_write("UPDATE persons SET name = 'Fake Kiln Co', is_company = 1 WHERE id = 'a4'")
        w = weave_connector.connector({"db": self.path, "skip": ["Fake Kiln Co"]})
        self.assertIsNone(w.get("a4"))
        self.assertIn("org: Fake Kiln Co", w.get("a1")["text"])

    def test_skip_by_tag(self):
        self.assertIsNotNone(weave_connector.connector({"db": self.path, "skip_tags": ["private"]}).get("a2"))    # no tags at all
        self.db.execute_write("CREATE TABLE book_tags(id TEXT, name TEXT)")
        self.db.execute_write("CREATE TABLE book_contact_tags(contact_id TEXT, tag_id TEXT)")
        self.db.execute_write("INSERT INTO book_tags VALUES('t1','Private')")
        self.db.execute_write("INSERT INTO book_contact_tags VALUES('a2','t1')")
        self.assertNotIn("Samplewood", self.everything(skip_tags=["private"])[1])

    def test_an_unknown_option_is_refused(self):
        for options in ({"skipp": ["Robin Samplewood"]}, {"skip": "Robin Samplewood"}, {"skip_tags": [1]}):
            with self.assertRaises(ValueError):
                weave_connector.connector({"db": self.path, **options})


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
