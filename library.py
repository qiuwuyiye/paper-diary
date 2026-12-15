"""Single, private reading library. This server never loads the local Cursor CLI."""
import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import sys
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / ".data" / "library.sqlite3"
MAX_BYTES = 16 * 1024 * 1024


class Conflict(Exception):
    pass


def validate(data):
    if not isinstance(data, dict) or not isinstance(data.get("papers"), list):
        raise ValueError("需要包含 papers 数组的备份。")
    notes = data.get("notes", {})
    if not isinstance(notes, dict) or not all(isinstance(v, str) for v in notes.values()):
        raise ValueError("日历笔记格式错误。")
    ids = set()
    for p in data["papers"]:
        if not isinstance(p, dict) or not isinstance(p.get("id"), str) or not p["id"] or p["id"] in ids:
            raise ValueError("论文 ID 缺失或重复。")
        ids.add(p["id"])
        for key in ("tags", "links", "figures", "revisits"):
            if not isinstance(p.get(key, []), list):
                raise ValueError("论文数据格式错误。")
        for key in ("title", "authors", "url", "abstract", "summary"):
            if not isinstance(p.get(key, ""), str):
                raise ValueError("题录格式错误。")
    return {"papers": data["papers"], "notes": notes}


class Library:
    """Persist the existing export format atomically, with optimistic concurrency."""

    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS library (
                id INTEGER PRIMARY KEY CHECK(id=1),
                revision INTEGER NOT NULL, document TEXT NOT NULL
            )""")
        self.path.chmod(0o600)

    def load(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT revision, document FROM library WHERE id=1").fetchone()
        if not row:
            return {"revision": 0, "papers": [], "notes": {}}
        return {"revision": row[0], **json.loads(row[1])}

    def revision(self):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT revision FROM library WHERE id=1").fetchone()
        return row[0] if row else 0

    def save(self, data, revision, clear=False):
        if type(revision) is not int or not 0 <= revision < 2**63 - 1:
            raise ValueError("无效版本号。")
        document = validate(data)
        encoded = json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(encoded.encode()) > MAX_BYTES - 256:
            raise ValueError("论文库超过大小限制。")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT revision, document FROM library WHERE id=1").fetchone()
            if revision != (row[0] if row else 0):
                raise Conflict("论文库已有其他修改，请导出当前改动后刷新。")
            if row and not clear and not document["papers"] and json.loads(row[1])["papers"]:
                raise ValueError("不能用空列表覆盖论文库。")
            db.execute("INSERT OR REPLACE INTO library VALUES (1, ?, ?)", (revision + 1, encoded))
        return revision + 1


class LibraryHandler(BaseHTTPRequestHandler):
    def respond(self, status, data, mime="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self, write=False):
        host = self.headers.get("Host", "").lower()
        port = self.server.server_port
        origins = {f"http://{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
        origin = "http://" + host
        if getattr(self.server, "public_origin", None) == "https://" + host:
            origin = self.server.public_origin
            origins.add(origin)
        return origin in origins and (not write or self.headers.get("Origin") == origin)

    def do_GET(self):
        path = urlsplit(self.path).path
        if not self.allowed():
            return self.respond(403, {"error": "不支持此访问地址。"})
        if path in ("/", "/index.html", "/paper-diary.html"):
            html = (ROOT / "paper-diary.html").read_bytes()
            mode = b"local" if self.server.local_tools else b"private"
            return self.respond(200, html.replace(b'data-mode="static"', b'data-mode="' + mode + b'"', 1),
                                "text/html; charset=utf-8")
        try:
            if path == "/api/library/revision":
                return self.respond(200, {"revision": self.server.library.revision()})
            if path == "/api/library":
                return self.respond(200, self.server.library.load())
            self.respond(404, {"error": "接口不存在。"})
        except (sqlite3.Error, ValueError):
            self.respond(500, {"error": "无法读取论文库。"})

    def do_PUT(self):
        if self.path != "/api/library":
            return self.respond(404, {"error": "接口不存在。"})
        if not self.allowed(write=True):
            return self.respond(403, {"error": "仅允许同源保存。"})
        if self.headers.get_content_type() != "application/json":
            return self.respond(415, {"error": "需要 JSON。"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= MAX_BYTES or "Transfer-Encoding" in self.headers:
                return self.respond(413, {"error": "正文大小不正确。"})
            self.connection.settimeout(10)
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError()
            revision = self.server.library.save(body, body.get("revision"), body.get("clear") is True)
        except Conflict as exc:
            return self.respond(409, {"error": str(exc)})
        except (ValueError, RecursionError, TypeError):
            return self.respond(400, {"error": "数据格式错误或未确认清空，原记录未更改。"})
        except sqlite3.Error:
            return self.respond(500, {"error": "数据库写入失败。"})
        self.respond(200, {"revision": revision})

    def log_message(self, *args):
        # Bookmark URLs can contain private paper titles.
        pass


def run(handler=LibraryHandler, host="127.0.0.1", port=8765, local_tools=False):
    server = ThreadingHTTPServer((host, port), handler)
    server.local_tools = local_tools
    server.library = Library()
    server.public_origin = os.getenv("PAPER_ORIGIN") if not local_tools else None
    print(f"Paper Diary  http://{host}:{port}  SQLite: {len(server.library.load()['papers'])} 篇", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--restore", help="Initialize an empty database from an export file or - for stdin")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.restore:
        backup = json.load(sys.stdin) if args.restore == "-" else json.loads(Path(args.restore).read_bytes())
        try:
            Library().save(backup, 0)
        except Conflict:
            parser.error("数据库已初始化，未覆盖；请使用界面的「导入 JSON」合并。")
        print(f"已恢复 {len(backup['papers'])} 篇论文。")
    else:
        run(host=args.host, port=args.port)
