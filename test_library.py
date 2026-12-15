import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest

import library
from sync_library import RemoteLibrary, Sync


SAMPLE = {"papers": [{"id": "a", "title": "Reading", "status": "queued"}],
          "notes": {"2026-12-15": "笔记"}}


class LibraryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "db.sqlite3"
        self.server = library.ThreadingHTTPServer(("127.0.0.1", 0), library.LibraryHandler)
        self.server.library = library.Library(self.path)
        self.server.local_tools = False
        self.server.public_origin = "https://paper.abracadabra.wang"
        self.host = f"127.0.0.1:{self.server.server_port}"
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, data=None, path="/api/library", **headers):
        conn = http.client.HTTPConnection(self.host, timeout=3)
        try:
            conn.request("GET" if data is None else "PUT", path,
                         None if data is None else json.dumps(data),
                         {"Content-Type": "application/json", "Origin": "http://" + self.host, **headers})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_restore_once_and_reopen(self):
        self.assertEqual(self.server.library.load()["revision"], 0)
        self.server.library.save({**SAMPLE, "settings": {"ignored": True}}, 0)
        with self.assertRaises(library.Conflict):
            library.Library(self.path).save(SAMPLE, 0)
        self.assertEqual(json.loads(self.request()[1]), {**SAMPLE, "revision": 1})
        updated = {**SAMPLE, "notes": {"2026-12-15": "新笔记"}}
        self.assertEqual(self.request({**updated, "revision": 1})[0], 200)
        self.assertEqual(library.Library(self.path).load(), {**updated, "revision": 2})

    def test_reject_stale_malformed_and_accidental_clear(self):
        self.server.library.save(SAMPLE, 0)
        self.assertEqual(self.request({**SAMPLE, "revision": 0})[0], 409)
        self.assertEqual(self.request({"revision": 1, "papers": [{}]})[0], 400)
        empty = {"revision": 1, "papers": [], "notes": {}}
        self.assertEqual(self.request(empty)[0], 400)
        self.assertEqual(json.loads(self.request()[1]), {**SAMPLE, "revision": 1})
        self.assertEqual(self.request({**empty, "clear": True})[0], 200)
        self.assertEqual(library.Library(self.path).load()["papers"], [])

    def test_two_way_sync_and_offline_edits(self):
        local = library.Library(self.path.with_name("mac.sqlite3"))
        remote = RemoteLibrary(self.server.server_port)
        local.save(SAMPLE, 0)
        sync = Sync(local, remote)
        self.assertEqual(sync.step(), 1)
        self.assertEqual(remote.load(), local.load())
        self.assertIsNone(sync.step())
        updated = remote.load()
        updated["papers"][0]["summary"] = "cloud"
        remote.save(updated, 1)
        sync.step()
        self.assertEqual(local.load()["papers"][0]["summary"], "cloud")
        left, right = local.load(), remote.load()
        left["papers"][0]["why"] = "offline edit"
        right["notes"]["2026-12-16"] = "cloud edit"
        local.save(left, 2)
        remote.save(right, 2)
        resumed = Sync(local, remote)
        resumed.step()
        self.assertEqual(local.load(), remote.load())
        self.assertEqual(remote.load()["papers"][0]["why"], "offline edit")
        self.assertEqual(local.load()["notes"]["2026-12-16"], "cloud edit")
        self.assertIsNone(resumed.step())
        local.save({"papers": [], "notes": {}}, 4, clear=True)
        self.assertEqual(resumed.step(), 0)
        self.assertEqual(remote.load()["papers"], [])

    def test_sync_conflict_preserves_both_copies(self):
        local = library.Library(self.path.with_name("mac.sqlite3"))
        remote = RemoteLibrary(self.server.server_port)
        local.save(SAMPLE, 0)
        sync = Sync(local, remote)
        sync.step()
        local.save({**SAMPLE, "notes": {"day": "left"}}, 1)
        remote.save({**SAMPLE, "notes": {"day": "right"}}, 1)
        with self.assertRaises(library.Conflict):
            sync.step()
        self.assertEqual(local.load()["notes"]["day"], "left")
        self.assertEqual(remote.load()["notes"]["day"], "right")

    def test_private_server(self):
        self.assertIn(b'data-mode="private"', self.request(path="/")[1])
        self.assertEqual(self.request(path="/api/guide")[0], 404)
        self.assertEqual(self.request(path="/.data/library.sqlite3")[0], 404)
        self.assertEqual(self.request(Host="unrelated.example")[0], 403)
        data = {**SAMPLE, "revision": 0}
        self.assertEqual(self.request(data, Origin="https://unrelated.example")[0], 403)
        self.assertEqual(self.request(data, Host="paper.abracadabra.wang",
                                      Origin=self.server.public_origin)[0], 200)
