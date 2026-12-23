"""The database browser and the document store."""
import json
import os
import sqlite3
import unittest

from hdlinux import databases as dbs
from tests.test_areas import Server


class SqlTest(unittest.TestCase):
    def test_single_and_read(self):
        self.assertEqual(dbs.single("SELECT 1; -- done\n;"), "SELECT 1")
        with self.assertRaises(ValueError):
            dbs.single("SELECT 1; DROP TABLE x")
        self.assertTrue(dbs.is_read("select replace(a, 'x', 'y') from t"))
        self.assertFalse(dbs.is_read("WITH a AS (SELECT 1) DELETE FROM t"))
        self.assertFalse(dbs.is_read("PRAGMA journal_mode = DELETE"))
        self.assertTrue(dbs.is_read("PRAGMA table_info(t)"))
        self.assertFalse(dbs.is_read("PRAGMA wal_checkpoint"))
        self.assertEqual(dbs.cell("x" * 3000)["size"], 3000)
        self.assertEqual(dbs.cell(b"\x01\x02"), {"blob": 2, "hex": "0102"})
        self.assertEqual(dbs.param({"hex": "ff"}), b"\xff")


class ApiTest(unittest.TestCase):
    def test_browse_query_docs(self):
        s = Server()
        try:
            d = os.path.join(s.home, "data")
            os.makedirs(d)
            p = os.path.join(d, "app.db")
            con = sqlite3.connect(p)
            con.execute("CREATE TABLE owners (id INTEGER PRIMARY KEY, name TEXT)")
            con.execute("CREATE TABLE pets (id INTEGER PRIMARY KEY, owner INTEGER REFERENCES owners(id), name TEXT)")
            con.executemany("INSERT INTO owners VALUES (?, ?)", [(1, "Ana"), (2, "Bo")])
            con.execute("INSERT INTO pets VALUES (1, 1, 'Rex')")
            con.commit()
            con.close()
            st, _, body = s.req("GET", "/api/db?refresh=1")
            files = json.loads(body)
            self.assertIn(("home", "data/app.db"), [(f["root"], f["path"]) for f in files])
            st, _, body = s.req("GET", "/api/db/schema?root=home&path=data/app.db")
            sch = json.loads(body)
            self.assertEqual(st, 200, body)
            self.assertEqual(sch["relations"], [{"from": "pets", "fromColumns": ["owner"], "to": "owners", "toColumns": ["id"]}])
            self.assertEqual([t["rows"] for t in sch["tables"]], [2, 1])
            st, _, body = s.req("GET", "/api/db/rows?root=home&path=data/app.db&table=owners&order=name&dir=desc")
            self.assertEqual(json.loads(body)["rows"], [[2, "Bo"], [1, "Ana"]])
            st, _, body = s.req("POST", "/api/db/query", {"root": "home", "path": "data/app.db", "sql": "SELECT name FROM owners WHERE id = ?", "params": [1]})
            self.assertEqual(json.loads(body)["rows"], [["Ana"]])
            self.assertEqual(s.req("POST", "/api/db/query", {"root": "home", "path": "data/app.db", "sql": "DELETE FROM pets"})[0], 400)
            st, _, body = s.req("POST", "/api/db/query", {"root": "home", "path": "data/app.db", "sql": "DELETE FROM pets", "write": True, "confirm": True})
            self.assertEqual(json.loads(body)["rowsAffected"], 1)
            self.assertEqual(s.req("GET", "/api/db/schema?root=home&path=../../etc/passwd")[0], 400)
            st, _, body = s.req("POST", "/api/docs/notes", {"title": "hi", "n": 5})
            self.assertEqual(st, 201)
            nid = json.loads(body)["_id"]
            self.assertEqual(json.loads(s.req("GET", '/api/docs/notes?q={"n":5}')[2])["total"], 1)
            self.assertEqual(json.loads(s.req("GET", '/api/docs/notes?q={"n":"5"}')[2])["total"], 0)
            self.assertEqual(s.req("PUT", f"/api/docs/notes/{nid}", {"title": "new"})[0], 200)
            self.assertEqual(json.loads(s.req("GET", "/api/docs")[2]), [{"name": "notes", "count": 1}])
            self.assertEqual(s.req("DELETE", "/api/docs/notes")[0], 200)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
