"""Reconcile the Mac SQLite library with its peer on the private SSH forward."""
from contextlib import closing
from http.client import HTTPConnection
import json
import sqlite3

from library import Conflict, MAX_BYTES, validate


class RemoteLibrary:
    def __init__(self, port=18765):
        self.port = port

    def request(self, path, data=None):
        # Never consult an HTTP proxy or follow a redirect with private data.
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request("GET" if data is None else "PUT", "/api/library" + path,
                         None if data is None else json.dumps(data, ensure_ascii=False).encode(),
                         {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
            response = conn.getresponse()
            if response.status == 409:
                raise Conflict("云端记录已更新，下一轮重新合并。")
            if response.status != 200:
                raise OSError(f"论文库 HTTP {response.status}")
            return json.loads(response.read(MAX_BYTES + 1024))

    def revision(self):
        return self.request("/revision")["revision"]

    def load(self):
        return self.request("")

    def save(self, data, revision, clear=False):
        result = self.request("", {**data, "revision": revision, "clear": clear})
        if result["revision"] != revision + 1:
            raise ValueError("Unexpected peer revision")
        return result["revision"]


MISSING = object()


def merge_value(base, local, remote):
    if local == remote or remote == base:
        return local
    if local == base:
        return remote
    if all(isinstance(v, dict) for v in (base, local, remote)):
        merged = {}
        for key in dict.fromkeys([*local, *remote, *base]):
            value = merge_value(base.get(key, MISSING), local.get(key, MISSING), remote.get(key, MISSING))
            if value is not MISSING:
                merged[key] = value
        return merged
    raise Conflict("同一字段在两端改动不同，暂停同步。请分别导出备份，将冲突字段改为相同内容。")


def merge(base, local, remote):
    # Compare papers by stable ID, not position: new entries prepend to the shelf.
    indexes = [{p["id"]: p for p in doc["papers"]} for doc in (base, local, remote)]
    papers = merge_value(*indexes)
    notes = merge_value(base["notes"], local["notes"], remote["notes"])
    return {"papers": list(papers.values()), "notes": notes}


class Sync:
    def __init__(self, local, remote):
        self.local, self.remote = local, remote
        with closing(sqlite3.connect(local.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS sync_checkpoint (
                id INTEGER PRIMARY KEY CHECK(id=1), local_rev INTEGER,
                remote_rev INTEGER, document TEXT NOT NULL
            )""")
            row = db.execute("SELECT local_rev,remote_rev,document FROM sync_checkpoint").fetchone()
        self.versions = row[:2] if row else None
        self.base = json.loads(row[2]) if row else {"papers": [], "notes": {}}

    def step(self):
        if self.versions == (self.local.revision(), self.remote.revision()):
            return None
        left, right = self.local.load(), self.remote.load()
        lv, rv = left["revision"], right["revision"]
        if self.versions and (lv < self.versions[0] or rv < self.versions[1]):
            raise Conflict("检测到数据库回退，请核对两端备份后再同步。")
        local, remote = validate(left), validate(right)
        result = merge(self.base, local, remote)
        # Only propagate a clear that followed a previously synced nonempty shelf.
        clear = bool(self.base["papers"]) and not result["papers"]
        if remote != result:
            rv = self.remote.save(result, rv, clear=clear)
        if local != result:
            lv = self.local.save(result, lv, clear=clear)
        # A failed write leaves the common ancestor intact for the next retry.
        with closing(sqlite3.connect(self.local.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO sync_checkpoint VALUES (1, ?, ?, ?)",
                       (lv, rv, json.dumps(result, ensure_ascii=False)))
        self.versions, self.base = (lv, rv), result
        return len(result["papers"])
