"""The database browser and the JSON document store (Databases.kt, DatabasesCore.kt).

SQLite files that modules keep are opened in place, read-only (a read-only connection never checkpoints or
changes the journal mode), one connection per request, and stopped after TIMEOUT_S. Writing is opt-in per
statement (write + confirm) and refused while the module owning the file runs. Documents live in
/var/lib/homedroid/db/docs.sqlite."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid

TIMEOUT_S = 10
ROW_CAP = 1000
COUNT_CAP = 100_000
MAX_PAGE = 1000
MAX_FILES = 300
MAX_DIRS = 5000
SCAN_S = 8
CACHE_S = 60
TEXT_PREVIEW = 2000
BLOB_PREVIEW = 32
MAX_DEPTH = 7
EXTENSIONS = ("db", "sqlite", "sqlite3")
SKIP = {"node_modules", ".git", "proc", "sys", "dev", "__pycache__", "site-packages", ".venv", "venv", ".cache", ".npm"}
SKIP_ALPINE = {"usr", "lib", "bin", "sbin", "run", "tmp", "etc", "media"}


class Interrupted(Exception):
    pass


# ---- SQL text (Sql) ----

def tokens(sql: str) -> list[tuple[str, str, int, int]]:
    out, i, n = [], 0, len(sql)
    while i < n:
        c, start = sql[i], i
        if c.isspace():
            i += 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            out.append(("c", "", start, i))
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(("c", "", start, i))
        elif c in "'\"`[":
            close = "]" if c == "[" else c
            i += 1
            while i < n:
                if sql[i] == close:
                    if close != "]" and i + 1 < n and sql[i + 1] == close:
                        i += 2
                    else:
                        break
                else:
                    i += 1
            i = min(i + 1, n)
            out.append(("q", sql[start:i], start, i))
        elif c.isalnum() or c in "_$" or ord(c) > 127:
            while i < n and (sql[i].isalnum() or sql[i] in "_$" or ord(sql[i]) > 127):
                i += 1
            out.append(("w", sql[start:i], start, i))
        else:
            i += 1
            out.append(("p", c, start, i))
    return out


def strip_comments(sql: str) -> str:
    out, last = [], 0
    for k, _, s, e in tokens(sql):
        if k == "c":
            out.append(sql[last:s] + " ")
            last = e
    return ("".join(out) + sql[last:]).strip()


def single(sql: str) -> str:
    toks = [t for t in tokens(sql) if t[0] != "c"]
    semi = next((i for i, t in enumerate(toks) if t[0] == "p" and t[1] == ";"), -1)
    if semi >= 0 and not all(t[0] == "p" and t[1] == ";" for t in toks[semi + 1:]):
        raise ValueError("Run one statement at a time")
    text = strip_comments(sql[:toks[semi][2]] if semi >= 0 else sql)
    if not text:
        raise ValueError("Enter an SQL statement")
    if len(text) > 100_000:
        raise ValueError("That statement is too long")
    return text


READ_START = {"SELECT", "WITH", "PRAGMA", "EXPLAIN"}
WRITES = {"INSERT", "UPDATE", "DELETE", "REPLACE"}
PRAGMA_ARGS = {"table_info", "table_xinfo", "table_list", "index_list", "index_info", "index_xinfo", "foreign_key_list",
               "foreign_key_check", "integrity_check", "quick_check"}
PRAGMA_ACTIONS = {"wal_checkpoint", "optimize", "incremental_vacuum", "shrink_memory", "writable_schema"}


def is_read(stmt: str) -> bool:
    toks = [t for t in tokens(stmt) if t[0] != "c"]
    if not toks or toks[0][0] != "w":
        return False
    first = toks[0][1].upper()
    if first not in READ_START:
        return False
    if first == "EXPLAIN":
        return True
    if first == "PRAGMA":
        name = toks[1][1] if len(toks) > 1 else ""
        if len(toks) > 2 and toks[2][1] == ".":
            name = toks[3][1] if len(toks) > 3 else ""
        name = name.lower()
        if any(t[0] == "p" and t[1] == "=" for t in toks) or name in PRAGMA_ACTIONS:
            return False
        return not any(t[0] == "p" and t[1] == "(" for t in toks) or name in PRAGMA_ARGS
    for i, t in enumerate(toks):
        w = t[1].upper()
        if t[0] == "w" and w in WRITES and (w != "REPLACE" or (i + 1 < len(toks) and toks[i + 1][1].upper() == "INTO")):
            return False
    return True


def capped(stmt: str, cap: int) -> str:
    first = next((t[1].upper() for t in tokens(stmt) if t[0] != "c"), "")
    return f"SELECT * FROM (\n{stmt}\n) LIMIT {cap + 1}" if first in ("SELECT", "WITH") else stmt


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def browse(table: str, columns: list[str], order: str | None, desc: bool, limit: int, offset: int) -> str:
    if not columns:
        raise ValueError("That table has no columns")
    if order is not None and order not in columns:
        raise ValueError(f"No column {order}")
    sel = ", ".join(f"CASE typeof({quote(c)}) WHEN 'blob' THEN substr({quote(c)}, 1, {BLOB_PREVIEW}) "
                    f"WHEN 'text' THEN substr({quote(c)}, 1, {TEXT_PREVIEW}) ELSE {quote(c)} END, length({quote(c)})" for c in columns)
    sort = f" ORDER BY {quote(order)} {'DESC' if desc else 'ASC'}" if order else ""
    return f"SELECT {sel} FROM {quote(table)}{sort} LIMIT {limit} OFFSET {offset}"


def count_sql(table: str, cap: int) -> str:
    return f"SELECT count(*) FROM (SELECT 1 FROM {quote(table)} LIMIT {cap + 1})"


def cell(v, size: int | None = None):
    if v is None or isinstance(v, (int, bool)):
        return v
    if isinstance(v, float):
        return v if v == v and abs(v) != float("inf") else str(v)
    if isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        return {"blob": size if size is not None else len(b), "hex": b[:BLOB_PREVIEW].hex()}
    if isinstance(v, str):
        if len(v) > TEXT_PREVIEW or (size is not None and size > len(v)):
            return {"text": v[:TEXT_PREVIEW], "size": max(size or 0, len(v))}
        return v
    return str(v)


def param(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, int):
        if v.bit_length() >= 64:
            raise ValueError("Number too large")
        return v
    if isinstance(v, (float, str)):
        return v
    if isinstance(v, dict):
        h = v.get("hex")
        if len(v) != 1 or not isinstance(h, str) or not re.fullmatch(r"([0-9a-fA-F]{2})*", h):
            raise ValueError('Parameters must be values or {"hex": …} for a blob')
        return bytes.fromhex(h)
    raise ValueError('Parameters must be strings, numbers, booleans, null or {"hex": …}')


def params(a) -> list:
    if a is None:
        return []
    if not isinstance(a, list) or len(a) > 999:
        raise ValueError("Too many parameters")
    return [param(x) for x in a]


# ---- documents (Docs) ----

DOC_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
DOC_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
DOC_PREFIX = "docs_"
META = {"_id", "_created", "_updated"}


def doc_table(col: str) -> str:
    if not DOC_NAME.fullmatch(col):
        raise ValueError("Collection names use letters, digits, - and _ (up to 64)")
    return quote(DOC_PREFIX + col)


def doc_id(s: str) -> str:
    if not DOC_ID.fullmatch(s):
        raise ValueError("Ids use letters, digits and . _ : - (up to 128)")
    return s


def doc_where(q: dict) -> tuple[str, list]:
    parts, args = [], []
    for key in sorted(q):
        if not key or len(key) > 128 or any(c in '"\\' or ord(c) < 32 for c in key):
            raise ValueError(f"Invalid filter field {key}")
        p = f'$."{key}"'
        v = q[key]
        if v is None:
            parts.append("json_type(data, ?) = 'null'")
            args.append(p)
        elif isinstance(v, bool):
            parts.append("json_type(data, ?) = ?")
            args += [p, "true" if v else "false"]
        elif isinstance(v, (int, float)):
            parts.append("json_type(data, ?) IN ('integer', 'real') AND json_extract(data, ?) = ?")
            args += [p, p, param(v)]
        elif isinstance(v, str):
            parts.append("json_type(data, ?) = 'text' AND json_extract(data, ?) = ?")
            args += [p, p, v]
        else:
            raise ValueError("Filter values must be strings, numbers, booleans or null")
    return (" WHERE " + " AND ".join(parts) if parts else ""), args


def doc_output(i: str, data: str, created: int, updated: int) -> dict:
    return {**json.loads(data), "_id": i, "_created": created, "_updated": updated}


# ---- files ----

def is_sqlite(header: bytes) -> bool:
    return len(header) >= 100 and header[:16] == b"SQLite format 3\x00"


def is_wal(header: bytes) -> bool:
    return is_sqlite(header) and header[18] == 2 and header[19] == 2


def header(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            h = f.read(100)
        return h if len(h) == 100 else None
    except OSError:
        return None


def resolve(base: str, rel: str) -> str | None:
    if not rel.strip() or "\0" in rel:
        return None
    root = os.path.realpath(base)
    f = os.path.realpath(os.path.join(root, rel.lstrip("/")))
    return f if f.startswith(root + os.sep) else None


def owner(path: str, prefixes: list[tuple[str, object]]):
    best = None
    for p, o in prefixes:
        if (not p or path == p or path.startswith(p + "/")) and (best is None or len(p) > len(best[0])):
            best = (p, o)
    return best[1] if best else None


class Databases:
    def __init__(self, layout, modules, files):
        self.layout, self.modules, self.files = layout, modules, files
        self.docs_dir = os.path.join(layout.state, "db")
        self.listed: tuple[float, list] | None = None
        self.lock = threading.Lock()
        self.docs_lock = threading.Lock()

    def roots(self):
        from .files import Root
        out = list(self.files().roots())
        if os.path.isdir(self.layout.alpine):
            out.append(Root("alpine", "Alpine (app settings and databases)", self.layout.alpine))
        if os.path.isdir(self.layout.appdata):
            out.append(Root("appdata", "Module data (containers)", self.layout.appdata))
        os.makedirs(self.docs_dir, exist_ok=True)
        out.append(Root("homedroid", "Homedroid documents", self.docs_dir))
        seen, uniq = set(), []
        for r in out:
            if r.id not in seen:
                seen.add(r.id)
                uniq.append(r)
        return uniq

    def owners(self) -> dict[str, list]:
        installed = self.modules.installed()
        alp = [(d.strip("/"), a) for a in installed for d in a.data]
        appdata = [(a.id, a) for a in installed]
        out: dict[str, list] = {"alpine": alp, "appdata": appdata}
        from .files import roots as file_roots  # library folders are named like the file browser's roots
        for r in file_roots(self.modules, getattr(self.files(), "home", "/home")):
            group = [a for a in installed if a.storage_path and re.sub(r"[^a-z0-9]", "", a.storage_key.lower())[:40] == r.id]
            if group:
                out[r.id] = [("", group[0])]
        return out

    def running(self, app) -> bool:
        if app is None:
            return False
        from .modules import unit_states
        try:
            names = [s.name for s in self.modules.specs(app)]
        except ValueError:
            return False
        return any(st and st != "stopped" for st, _ in unit_states(names).values())

    def describe(self, root, rel: str, path: str, head: bytes, owners) -> dict:
        o = owner(rel, owners.get(root.id, []))
        st = os.stat(path)
        try:
            wal = os.path.getsize(path + "-wal")
        except OSError:
            wal = 0
        return {"root": root.id, "rootLabel": root.label, "path": rel, "name": os.path.basename(path), "size": st.st_size,
                "walSize": wal, "modified": int(st.st_mtime * 1000), "wal": is_wal(head), "app": o.name if o else None,
                "inUse": self.running(o)}

    def list(self, refresh: bool) -> list:
        with self.lock:
            if self.listed and not refresh and time.time() - self.listed[0] < CACHE_S:
                return self.listed[1]
            deadline = time.time() + SCAN_S
            found, owners = [], self.owners()
            for root in self.roots():
                base = os.path.realpath(root.path)
                dirs = [0]

                def walk(d: str, depth: int):
                    if len(found) >= MAX_FILES or dirs[0] >= MAX_DIRS or time.time() > deadline:
                        return
                    dirs[0] += 1
                    try:
                        names = sorted(os.listdir(d))
                    except OSError:
                        return
                    for n in names:
                        p = os.path.join(d, n)
                        if os.path.islink(p):
                            continue
                        if os.path.isdir(p):
                            if not (n in SKIP or depth + 1 > MAX_DEPTH or (root.id == "alpine" and depth == 0 and n in SKIP_ALPINE)):
                                walk(p, depth + 1)
                        elif n.rsplit(".", 1)[-1].lower() in EXTENSIONS and "." in n and len(found) < MAX_FILES:
                            h = header(p)
                            if h and is_sqlite(h):
                                found.append(self.describe(root, os.path.relpath(p, base), p, h, owners))
                if os.path.isdir(base):
                    walk(base, 0)
            self.listed = (time.time(), found)
            return found

    def target(self, q: dict):
        root = next((r for r in self.roots() if r.id == q.get("root")), None)
        if root is None:
            raise ValueError("No such location")
        f = resolve(root.path, q.get("path") or "")
        if f is None:
            raise ValueError(f"Pick a file inside {root.label}")
        h = header(f) if os.path.isfile(f) else None
        if not h or not is_sqlite(h):
            raise ValueError(f"{os.path.basename(f)} is not an SQLite database")
        return root, os.path.relpath(f, os.path.realpath(root.path)), f, h

    @staticmethod
    def connect(path: str, write: bool) -> sqlite3.Connection:
        uri = "file:" + path.replace("?", "%3f").replace("#", "%23") + ("?mode=rw" if write else "?mode=ro")
        con = sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None, check_same_thread=False)
        return con

    @staticmethod
    def timed(con: sqlite3.Connection, seconds: float = TIMEOUT_S):
        deadline = time.monotonic() + seconds
        con.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 10000)

    def handle(self, method: str, seg: list[str], body: dict, query: dict) -> tuple[int, object]:
        q = {k: v[0] for k, v in query.items()}
        try:
            if method == "GET" and not seg:
                return 200, self.list(q.get("refresh") == "1")
            if method == "GET" and seg in (["schema"], ["rows"]):
                root, rel, f, h = self.target(q)
                con = self.connect(f, False)
                try:
                    return 200, (self.schema(con, root, rel, f, h) if seg == ["schema"] else self.rows(con, q))
                finally:
                    con.close()
            if method == "POST" and seg == ["query"]:
                return self.query(body)
        except ValueError as e:
            return 400, {"error": str(e)}
        except sqlite3.OperationalError as e:
            m = str(e)
            if "interrupted" in m:
                return 408, {"error": f"Stopped after {TIMEOUT_S} seconds; narrow the query down"}
            if "locked" in m or "busy" in m:
                return 409, {"error": "The database is busy; try again"}
            return 400, {"error": m or "SQLite error"}
        except sqlite3.Error as e:
            return 400, {"error": str(e) or "SQLite error"}
        return 404, {"error": "no such endpoint"}

    def schema(self, con, root, rel, f, h) -> dict:
        objects = con.execute("SELECT type, name, sql FROM sqlite_master WHERE type IN ('table', 'view') ORDER BY name").fetchall()
        tables = []
        for typ, name, sql in objects:
            virtual = (sql or "").lstrip().upper().startswith("CREATE VIRTUAL")
            o = {"name": name, "type": "virtual" if virtual else typ, "sql": sql, "internal": name.startswith("sqlite_")}
            try:
                o["columns"] = [{"name": r[1], "type": r[2] or "", "notnull": bool(r[3]), "default": r[4], "pk": r[5]}
                                for r in con.execute(f"PRAGMA table_info({quote(name)})")]
                idx = []
                for r in con.execute(f"PRAGMA index_list({quote(name)})").fetchall():
                    cols = [c[2] or "(expression)" for c in con.execute(f"PRAGMA index_info({quote(r[1])})")]
                    idx.append({"name": r[1], "unique": bool(r[2]), "origin": r[3] if len(r) > 3 else "c",
                                "partial": len(r) > 4 and bool(r[4]), "columns": cols})
                o["indexes"] = idx
                fks: dict = {}
                for r in con.execute(f"PRAGMA foreign_key_list({quote(name)})"):
                    fk = fks.setdefault(r[0], {"table": r[2], "from": [], "to": [], "onUpdate": r[5], "onDelete": r[6]})
                    fk["from"].append(r[3])
                    fk["to"].append(r[4])
                o["foreignKeys"] = list(fks.values())
            except sqlite3.Error as e:
                o["error"] = str(e)
            tables.append(o)
        self.timed(con)
        for o in tables:
            n = None
            if "error" not in o:
                try:
                    n = con.execute(count_sql(o["name"], COUNT_CAP)).fetchone()[0]
                except sqlite3.Error:
                    n = None
            o["rows"] = n
            o["rowsCapped"] = n is not None and n > COUNT_CAP
        con.set_progress_handler(None, 0)
        relations = [{"from": t["name"], "fromColumns": fk["from"], "to": fk["table"], "toColumns": fk["to"]}
                     for t in tables for fk in t.get("foreignKeys", [])]
        trig = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' ORDER BY name")]
        return {"file": self.describe(root, rel, f, h, self.owners()), "sqlite": con.execute("SELECT sqlite_version()").fetchone()[0],
                "journal": con.execute("PRAGMA journal_mode").fetchone()[0], "userVersion": con.execute("PRAGMA user_version").fetchone()[0],
                "tables": tables, "relations": relations, "triggers": trig}

    def rows(self, con, q: dict) -> dict:
        table = q.get("table") or ""
        if not con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name = ?", (table,)).fetchone():
            raise ValueError(f"No table {table}")
        cols = [(r[1], r[2] or "") for r in con.execute(f"PRAGMA table_info({quote(table)})")]

        def num(k, d):
            try:
                return int(q.get(k) or d)
            except ValueError:
                return d
        limit = max(1, min(num("limit", 100), MAX_PAGE))
        offset = max(0, num("offset", 0))
        sql = browse(table, [c for c, _ in cols], q.get("order") or None, (q.get("dir") or "").lower() == "desc", limit, offset)
        self.timed(con)
        rows = []
        for r in con.execute(sql):
            rows.append([cell(r[2 * i], r[2 * i + 1]) if isinstance(r[2 * i], (str, bytes)) else cell(r[2 * i]) for i in range(len(cols))])
        try:
            total = con.execute(count_sql(table, COUNT_CAP)).fetchone()[0]
        except sqlite3.OperationalError:
            total = None
        return {"table": table, "columns": [c for c, _ in cols], "types": [t for _, t in cols], "offset": offset, "limit": limit,
                "total": total, "totalCapped": total is not None and total > COUNT_CAP, "rows": rows}

    def query(self, body: dict) -> tuple[int, dict]:
        root, rel, f, h = self.target({"root": body.get("root"), "path": body.get("path")})
        stmt = single(str(body.get("sql") or ""))
        args = params(body.get("params"))
        read = is_read(stmt)
        write = bool(body.get("write"))
        if not write and not read:
            raise ValueError("Only SELECT, WITH, PRAGMA and EXPLAIN run read-only; turn on writing to change the database")
        if write:
            if not body.get("confirm"):
                raise ValueError("Writing changes the database: confirm it first")
            o = owner(rel, self.owners().get(root.id, []))
            if o is not None and self.running(o):
                return 409, {"error": f"{o.name} is running and uses this database; stop it before writing to it"}
            if not os.access(f, os.W_OK):
                raise ValueError(f"{os.path.basename(f)} can't be written")
            self.listed = None
        started = time.monotonic()
        con = self.connect(f, write)
        try:
            if not read:
                cur = con.execute(stmt, args)
                out = {"columns": [], "rows": [], "rowsAffected": cur.rowcount, "truncated": False}
            else:
                self.timed(con)
                cur = con.execute(capped(stmt, ROW_CAP), args)
                cols = [d[0] for d in cur.description or []]
                rows = cur.fetchmany(ROW_CAP + 1)
                out = {"columns": cols, "rows": [[cell(v) for v in r] for r in rows[:ROW_CAP]], "rowsAffected": None,
                       "truncated": len(rows) > ROW_CAP}
        finally:
            con.close()
        out["ms"] = int((time.monotonic() - started) * 1000)
        return 200, out

    # ---- documents ----

    def docs_db(self) -> sqlite3.Connection:
        os.makedirs(self.docs_dir, exist_ok=True)
        return sqlite3.connect(os.path.join(self.docs_dir, "docs.sqlite"), isolation_level=None, timeout=5)

    def handle_docs(self, method: str, seg: list[str], body, query: dict) -> tuple[int, object]:
        try:
            col = seg[0] if seg and seg[0] else None
            did = doc_id(seg[1]) if len(seg) > 1 else None
            with self.docs_lock:
                con = self.docs_db()
                try:
                    if col is None and method == "GET":
                        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND substr(name, 1, ?) = ? "
                                                           "ORDER BY name", (len(DOC_PREFIX), DOC_PREFIX))]
                        return 200, [{"name": n[len(DOC_PREFIX):], "count": con.execute(f"SELECT count(*) FROM {quote(n)}").fetchone()[0]}
                                     for n in names]
                    if col is None or len(seg) > 2:
                        return 404, {"error": "no such endpoint"}
                    table = doc_table(col)
                    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (DOC_PREFIX + col,)).fetchone()
                    if method == "GET" and did is None:
                        if not exists:
                            return 404, {"error": f"No collection {col}"}
                        raw = (query.get("q") or [""])[0]
                        filt = json.loads(raw) if raw.strip() else {}
                        if not isinstance(filt, dict):
                            raise ValueError("The filter must be a JSON object")
                        limit = max(1, min(int((query.get("limit") or ["50"])[0] or 50), MAX_PAGE))
                        offset = max(0, int((query.get("offset") or ["0"])[0] or 0))
                        where, args = doc_where(filt)
                        total = con.execute(f"SELECT count(*) FROM {table}{where}", args).fetchone()[0]
                        items = [doc_output(*r) for r in con.execute(
                            f"SELECT id, data, created, updated FROM {table}{where} ORDER BY created, id LIMIT {limit} OFFSET {offset}", args)]
                        return 200, {"collection": col, "total": total, "offset": offset, "limit": limit, "items": items}
                    if method == "GET":
                        r = con.execute(f"SELECT id, data, created, updated FROM {table} WHERE id = ?", (did,)).fetchone() if exists else None
                        return (200, doc_output(*r)) if r else (404, {"error": f"No document {did}"})
                    if method in ("POST", "PUT") and not isinstance(body, dict):
                        raise ValueError("A document is a JSON object")
                    if method == "POST" and did is None:
                        con.execute(f"CREATE TABLE IF NOT EXISTS {table} (id TEXT PRIMARY KEY NOT NULL, data TEXT NOT NULL, "
                                    "created INTEGER NOT NULL, updated INTEGER NOT NULL)")
                        new = doc_id(str(body.get("_id") or uuid.uuid4().hex))
                        now = int(time.time() * 1000)
                        data = json.dumps({k: v for k, v in body.items() if k not in META})
                        try:
                            con.execute(f"INSERT INTO {table} (id, data, created, updated) VALUES (?, ?, ?, ?)", (new, data, now, now))
                        except sqlite3.IntegrityError:
                            return 409, {"error": f"A document {new} already exists in {col}"}
                        return 201, doc_output(new, data, now, now)
                    if not exists:
                        return 404, {"error": f"No collection {col}"}
                    if method == "PUT" and did is not None:
                        now = int(time.time() * 1000)
                        n = con.execute(f"UPDATE {table} SET data = ?, updated = ? WHERE id = ?",
                                        (json.dumps({k: v for k, v in body.items() if k not in META}), now, did)).rowcount
                        if not n:
                            return 404, {"error": f"No document {did}"}
                        return 200, doc_output(*con.execute(f"SELECT id, data, created, updated FROM {table} WHERE id = ?", (did,)).fetchone())
                    if method == "DELETE" and did is not None:
                        n = con.execute(f"DELETE FROM {table} WHERE id = ?", (did,)).rowcount
                        return (200, {"ok": True}) if n else (404, {"error": f"No document {did}"})
                    if method == "DELETE":
                        con.execute(f"DROP TABLE {table}")
                        return 200, {"ok": True}
                finally:
                    con.close()
        except (ValueError, json.JSONDecodeError) as e:
            return 400, {"error": str(e)}
        except sqlite3.Error as e:
            return 400, {"error": str(e)}
        return 404, {"error": "no such endpoint"}
