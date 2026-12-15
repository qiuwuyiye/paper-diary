"""Offline tests: ephemeral HTTP port, synthetic papers, disposable fake CLI."""

import copy
import http.client
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request

import paper_guide as pg
import serve


PAPER = {"title": "Synthetic", "authors": "A", "venue": "V", "year": "2026", "abstract": "Test."}
GUIDE = copy.deepcopy(pg.GUIDE_SHAPE)
GUIDE.update(delta="对比未知。", innovations=["提出示例方法。"])
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"><path/></svg>'


def envelope(guide):
    return {"type": "result", "subtype": "success", "is_error": False, "result": json.dumps(guide)}


class FixtureServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class QuietHandler(serve.Handler):
            def log_message(self, *_):
                pass

        cls.server = serve.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def request(self, method="POST", path="/api/guide", body=None, override=None, remove=(), add=()):
        host = f"127.0.0.1:{self.server.server_port}"
        if body is None:
            body = json.dumps(PAPER).encode()
        headers = {"Host": host, "Origin": "http://" + host, "Content-Type": "application/json",
                   "Content-Length": str(len(body)), **(override or {})}
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        try:
            conn.putrequest(method, path, skip_host=True)
            for name, value in [*headers.items(), *add]:
                if name not in remove:
                    conn.putheader(name, value)
            conn.endheaders(body)
            resp = conn.getresponse()
            return resp.status, resp.headers, resp.read()
        finally:
            conn.close()

    def verify_fallback(self, result, status):
        code, headers, body = result
        self.assertEqual(code, status)
        self.assertEqual(headers.get_content_type(), "application/json")
        data = json.loads(body)
        self.assertEqual(set(data), {"error", "fallback"})
        self.assertIs(data["fallback"], True)
        self.assertTrue(data["error"])
        return data["error"]

    def test_browser_origin_and_framing(self):
        port = self.server.server_port
        with patch.object(pg, "generate_guide", return_value=GUIDE) as generate:
            for name in ("127.0.0.1", "localhost"):
                h = f"{name}:{port}"
                code, headers, data = self.request(override={"Host": h, "Origin": "http://" + h})
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(data), {"guide": GUIDE})
                self.assertEqual(headers["Cache-Control"], "no-store")
                generate.assert_called_with(PAPER)
            generate.reset_mock()
            for status, args in (
                (403, {"remove": ["Origin"]}), (403, {"remove": ["Host"]}),
                (403, {"add": [("Origin", f"http://127.0.0.1:{port}")]}),
                (403, {"add": [("Host", f"127.0.0.1:{port}")]}),
                (403, {"override": {"Origin": "null"}}),
                (403, {"override": {"Origin": f"http://localhost:{port}"}}),
                (403, {"override": {"Origin": "http://127.0.0.1:1"}}),
                (403, {"override": {"Host": "papers.invalid", "Origin": "http://papers.invalid"}}),
                (413, {"override": {"Content-Length": str(pg.BODY_LIMIT + 1)}}),
                (400, {"add": [("Content-Length", "2")]}),
                (400, {"override": {"Transfer-Encoding": "chunked"}}),
                (400, {"remove": ["Content-Length"]}),
                (415, {"override": {"Content-Type": "text/plain"}}),
            ):
                with self.subTest(args=args):
                    self.verify_fallback(self.request(**args), status)
            generate.assert_not_called()

    def test_bad_paper_never_reaches_agent(self):
        with patch.object(pg, "generate_guide") as generate:
            for raw in (b"{", b'{"a":NaN}', b"\xff", b'{"title":"a","title":"b","abstract":"A"}',
                        b'{ "title":"t","abstract":"\\ud800" }',
                        json.dumps({**PAPER, "privateNote": "private"}).encode(),
                        json.dumps({**PAPER, "abstract": "a" * 16001}).encode(),
                        b'["title"]', b'{"title":"t","abstract":" "}'):
                self.verify_fallback(self.request(body=raw), 400)
            generate.assert_not_called()

    def test_missing_and_busy(self):
        with patch.object(pg, "installed_cli", return_value=None):
            self.verify_fallback(self.request(), 503)
        with pg.SLOTS, patch.object(pg, "installed_cli", return_value="not-executed"):
            self.verify_fallback(self.request(), 429)

    def test_incomplete_upload_times_out_before_cli(self):
        with patch.object(serve, "GUIDE_BODY_TIMEOUT", 0.1), patch.object(pg, "generate_guide") as generate:
            self.verify_fallback(self.request(body=b"{", override={"Content-Length": "2"}), 408)
            generate.assert_not_called()

    def test_cli_paths(self):
        # A fake executable with assertions in the child tests real argv, environment,
        # deadlines and serialization. Never use the real login or send a paper.
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp) / "cursor-agent"
            for scenario, expected in (("unlogged", 401), ("timeout", 504),
                                       ("invalid", 502), ("error", 503), ("success", 200)):
                script = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
mode = {scenario!r}
assert Path.cwd().name.startswith('paper-guide-') and Path.cwd() != Path.home()
hook = json.loads((Path.cwd()/'.cursor/hooks.json').read_text())['hooks']['preToolUse'][0]
assert hook['failClosed'] and 'exit 2' in hook['command']
assert not any(k in os.environ for k in ('CURSOR_API_KEY','OPENAI_API_KEY','CURSOR_API_ENDPOINT','PERSONAL_NOTE'))
if args == ['status', '--format', 'json']:
    print(json.dumps({{'isAuthenticated':mode != 'unlogged','status':'authenticated' if mode != 'unlogged' else 'unauthenticated','userInfo':'private-test-address'}}))
else:
    assert mode != 'unlogged'
    assert args[:-1] == ['--print','--mode','ask','--sandbox','enabled','--trust','--output-format','stream-json','--']
    assert json.loads(args[-1].split('资料：\\n')[-1]) == {PAPER!r}
    assert 'private-test-address' not in args[-1]
    if mode == 'timeout': time.sleep(20)
    if mode == 'error':
        print('private-test-address'); sys.exit(1)
    print('invalid-private-test-address' if mode == 'invalid' else {json.dumps(envelope(GUIDE))!r})
"""
                cli.write_text(script)
                cli.chmod(0o700)
                with self.subTest(scenario=scenario), patch.object(pg, "installed_cli", return_value=str(cli)), \
                        patch.object(pg, "ANSWER_TIMEOUT", 0.25 if scenario == "timeout" else 4), \
                        patch.dict(os.environ, {"CURSOR_API_KEY": "test-key", "OPENAI_API_KEY": "test-key",
                                                "PERSONAL_NOTE": "test", "CURSOR_API_ENDPOINT": "test"}):
                    start = time.monotonic()
                    result = self.request()
                    if scenario == "success":
                        self.assertEqual((result[0], json.loads(result[2])), (200, {"guide": GUIDE}))
                    else:
                        error = self.verify_fallback(result, expected)
                        self.assertNotIn("private-test-address", error)
                        if scenario == "unlogged":
                            self.assertIn("连接 Cursor", error)
                        if scenario == "timeout":
                            self.assertLess(time.monotonic() - start, 3)

    def test_stream_reports_progress_and_a_terminal_result(self):
        def good(paper, progress):
            self.assertEqual(paper, PAPER)
            progress("reading")
            return GUIDE
        for fn, expected in ((good, {"guide":GUIDE}), (pg.LoginRequired(), {"status":401,"error":"连接 Cursor 后即可解读。"})):
            with patch.object(pg, "generate_guide", side_effect=fn), patch.dict(pg._RECENT, {}, clear=True):
                code, headers, raw=self.request(override={"Accept":"application/x-ndjson"})
                self.assertEqual((code,headers.get_content_type()),(200,"application/x-ndjson"))
                events=[json.loads(line) for line in raw.splitlines()]
                self.assertEqual(events[0],{"phase":"connecting"})
                self.assertEqual(events[-1],expected)
                if fn is good:self.assertIn({"phase":"reading"},events)

    def test_only_success_is_reused_and_regenerate_bypasses_cache(self):
        with patch.dict(pg._RECENT, {}, clear=True), patch.object(pg, "generate_guide", side_effect=[
                pg.GuideError(504,"timeout"), GUIDE, pg.GuideError(502,"invalid")]) as generate:
            with self.assertRaises(pg.GuideError):
                pg.guide_for_page(PAPER, lambda _: None)
            for _ in range(2):
                self.assertEqual(pg.guide_for_page(PAPER, lambda _: None),GUIDE)
            with self.assertRaises(pg.GuideError):
                pg.guide_for_page(PAPER, lambda _: None, refresh=True)
            self.assertEqual(pg.guide_for_page(PAPER, lambda _: None),GUIDE)
            self.assertEqual(generate.call_count,3)

    def test_account_endpoints(self):
        with patch.object(pg.CONNECTION, "request", return_value={"state":"disconnected"}) as session:
            for path, start in (("/api/cursor/status", False), ("/api/cursor/connect", True)):
                code, headers, raw = self.request(path=path, body=b"{}")
                self.assertEqual((code, json.loads(raw)), (200, {"state":"disconnected"}))
                session.assert_called_with(start=start)
                self.assertEqual(headers["Cache-Control"], "no-store")
                session.reset_mock()
                self.verify_fallback(self.request(path=path, body=b"{}", remove=["Origin"]), 403)
                self.verify_fallback(self.request(path=path), 400)
                self.assertNotEqual(self.request(method="GET", path=path, body=b"")[0], 200)
                session.assert_not_called()

    def test_account_login_lifecycle(self):
        # A real child process exercises split stdout/stderr, single-flight login,
        # expiration/retry and independent verification of the resulting session.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cli = root / "fake"
            cli.write_text(f"""#!{sys.executable}
import json,os,sys,time
from pathlib import Path
r=Path({tmp!r})
if sys.argv[1:] == ['status','--format','json']:
 print(json.dumps({{'isAuthenticated':(r/'done').exists(),'private':'not-for-browser'}}))
elif sys.argv[1:] == ['login']:
 assert os.environ['NO_OPEN_BROWSER']=='1'
 with (r/'count').open('a') as f: f.write('1')
 sys.stderr.write('https://cursor.com/loginDeepControl?');sys.stderr.flush()
 time.sleep(.03);print('test=fixture',file=sys.stderr,flush=True)
 while not (r/'done').exists(): time.sleep(.02)
else: sys.exit(1)
""")
            cli.chmod(0o700)
            session = pg.CursorConnection(timeout=.5)
            def wait_for(pred):
                timeout=time.monotonic()+3
                while time.monotonic()<timeout:
                    if pred(): return
                    time.sleep(.02)
                self.fail("login state did not settle")
            with patch.object(pg, "installed_cli", return_value=str(cli)):
                self.assertEqual(session.request(), {"state":"disconnected"})
                self.assertFalse((root/"count").exists())
                self.assertEqual(session.request(True)["state"], "authorizing")
                wait_for(lambda: session.request().get("url")=="https://cursor.com/loginDeepControl?test=fixture")
                self.assertEqual(session.request(True)["state"], "authorizing")
                wait_for(lambda: not session.running)
                self.assertEqual(session.request(), {"state":"expired"})
                self.assertEqual(session.request(True)["state"], "authorizing")
                wait_for(lambda: session.request().get("url"))
                (root/"done").touch()
                wait_for(lambda: not session.running)
                self.assertEqual(session.request(True), {"state":"ready"})
                self.assertEqual((root/"count").read_text(),"11")
        for url in ("https://cursor.com.bad/loginDeepControl?q=1","https://cursor.com@other.test/loginDeepControl?q=1",
                    "https://cursor.com/other?q=1","http://cursor.com/loginDeepControl?q=1"):
            self.assertIsNone(pg.authorization_url(url))

    def test_figure_proxy(self):
        for i, (content, declared, expected) in enumerate((
                (SVG, "image/svg+xml; charset=utf-8", "image/svg+xml"),
                (b"\x89PNG\r\n\x1a\n", "application/octet-stream", "image/png"),
                (b"<html></html>", "text/html", None), (b"<html/>", "image/svg+xml", None),
                (SVG, "text/html", None), (b"not an image", "image/png", None))):
            response = io.BytesIO(content)
            response.headers = {"Content-Type": declared}
            target = f"https://arxiv.org/fixture{i}.png"
            with patch.dict(serve.FIG_CACHE, {}, clear=True), patch("urllib.request.build_opener") as opener:
                opener.return_value.open.return_value = response
                code, headers, data = self.request("GET", "/api/fig?url=" + target, b"")
                self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
                if expected:
                    self.assertEqual((code, headers["Content-Type"], data), (200, expected, content))
                    if expected == "image/svg+xml":
                        self.assertIn("sandbox;", headers["Content-Security-Policy"])
                        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
                else:
                    self.assertEqual(code, 404)
                    self.assertNotIn(target, serve.FIG_CACHE)
        with self.assertRaises(ValueError):
            serve.FigureRedirect().redirect_request(Request("https://arxiv.org/f"), None, 302,
                                                    "Found", {}, "https://papers.invalid/img.png")


class GuideValidation(unittest.TestCase):
    def test_real_auto_routing_prefix_is_not_part_of_the_json(self):
        response=envelope(GUIDE)
        for reply in [response["result"], "```json\n"+response["result"]+"\n```"]:
            raw=json.dumps({**response,"result":"> Auto routed to Grok 4.7\r\n\r\n"+reply}).encode()
            self.assertEqual(pg.parse_result(raw),GUIDE)
        with self.assertRaises(pg.GuideError):
            pg.parse_result(json.dumps({**response,"result":"> Auto routed to Grok 4.7\n\n{}"}).encode())

    def test_complete_markdown_fenced_reply(self):
        response=envelope(GUIDE)
        response["result"]="```json\n"+response["result"]+"\n```"
        self.assertEqual(pg.parse_result(json.dumps(response).encode()),GUIDE)

    def test_invalid_cli_success_is_not_a_guide(self):
        for obj in ({}, {**envelope(GUIDE), "is_error": True},
                    {**envelope(GUIDE), "result": "```json\n{}\n```"},
                    envelope({**GUIDE, "innovations": {"fake": "list"}}),
                    envelope({**GUIDE, "novelty": {"note": "n", "level": "很高"}}),
                    envelope({**GUIDE, "influence": {"level": "不清楚"}}),
                    envelope({**GUIDE, "explainability": {"level": "低", "note": None}}),
                    envelope({**GUIDE, "account": "private"})):
            with self.assertRaises(pg.GuideError) as error:
                pg.parse_result(json.dumps(obj).encode())
            self.assertEqual(error.exception.status, 502)


if __name__ == "__main__":
    unittest.main()
