#!/usr/bin/env python3
"""Android APK 远端连接入口的回归测试：URL 校验、连接页与后端透传。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("android_connect", BASE / "android" / "connect.py")
_mod = importlib.util.module_from_spec(_spec)
assert _spec and _spec.loader
_spec.loader.exec_module(_mod)


class _Collector:
    """最小 ASGI 收/发工具。"""

    def __init__(self, body: bytes = b"", scope_type: str = "http") -> None:
        self.body = body
        self.scope_type = scope_type
        self.sent: list[dict] = []

    async def receive(self):
        return {"type": "http.request" if self.scope_type == "http" else self.scope_type,
                "body": self.body, "more_body": False}

    async def send(self, msg):
        self.sent.append(msg)


class _Backend:
    def __init__(self) -> None:
        self.scopes: list[dict] = []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope)
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b"backend"})


def _http(path: str = "/", method: str = "GET", query: bytes = b""):
    return {"type": "http", "path": path, "method": method, "query_string": query,
            "headers": [], "scheme": "http"}


class UrlTests(unittest.TestCase):
    def test_valid_urls(self) -> None:
        self.assertEqual(_mod.normalize_url("https://abc.trycloudflare.com"),
                         "https://abc.trycloudflare.com/")
        self.assertEqual(_mod.normalize_url(" http://192.168.1.5:6573/chat "),
                         "http://192.168.1.5:6573/chat")
        self.assertEqual(_mod.normalize_url("https://x.example/a?token=abc#frag"),
                         "https://x.example/a?token=abc")
        # query 保留、fragment 去掉、空 path 补根
        self.assertEqual(_mod.normalize_url("https://x.example/?q=1"), "https://x.example/?q=1")

    def test_rejected_urls(self) -> None:
        for raw in ("", "ftp://x.example", "javascript:alert(1)", "file:///sdcard/x",
                    "https://", "https://user:pw@x.example", "https://x.example:99999/",
                    "https://x.example/a b", "https://127.0.0.1:6573/", "http://localhost:6573/",
                    "x" * 3000, "https://x.example/\nLocation: evil"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                _mod.normalize_url(raw)

    def test_save_load_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            self.assertEqual(_mod.load_url(base), "")
            url = _mod.save_url(base, "https://tunnel.example")
            self.assertEqual(url, "https://tunnel.example/")
            self.assertEqual(_mod.load_url(base), url)
            self.assertEqual((base / "remote_url.txt").read_text(encoding="utf-8"), url)
            (base / "remote_url.txt").write_text("javascript:bad", encoding="utf-8")
            self.assertEqual(_mod.load_url(base), "")
            _mod.clear_url(base)
            self.assertFalse((base / "remote_url.txt").exists())

    def test_page_html_contains_url_and_entrypoints(self) -> None:
        page = _mod.page_html("https://tunnel.example/").decode("utf-8")
        for token in ('id="u"', 'id="go"', 'id="local"', 'id="clear"',
                      "__connect/save", "__connect/clear", "/?local=1",
                      "https://tunnel.example/", "trycloudflare.com"):
            self.assertIn(token, page)


class ConnectAppTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.backend = _Backend()
        self.app = _mod.ConnectApp(self.backend, self.base)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, scope, body: bytes = b""):
        col = _Collector(body, scope.get("type", "http"))
        asyncio.run(self.app(scope, col.receive, col.send))
        return col

    def test_root_shows_connect_page(self) -> None:
        col = self._call(_http())
        self.assertEqual(col.sent[0]["status"], 200)
        self.assertIn(b"__connect/save", col.sent[1]["body"])
        self.assertEqual(self.backend.scopes, [])

    def test_local_flag_and_other_paths_go_to_backend(self) -> None:
        col = self._call(_http("/", query=b"local=1"))
        self.assertEqual(col.sent[1]["body"], b"backend")
        self.assertEqual(self.backend.scopes[0]["query_string"], b"local=1")
        self._call(_http("/ws"))
        self._call(_http("/api/health"))
        self.assertEqual(len(self.backend.scopes), 3)

    def test_non_http_scopes_go_to_backend(self) -> None:
        self._call({"type": "websocket", "path": "/ws"})
        self._call({"type": "lifespan"})
        self.assertEqual([s["type"] for s in self.backend.scopes], ["websocket", "lifespan"])

    def test_save_command(self) -> None:
        body = json.dumps({"url": "https://abc.trycloudflare.com"}).encode("utf-8")
        col = self._call(_http("/__connect/save", "POST"), body)
        self.assertEqual(col.sent[0]["status"], 200)
        out = json.loads(col.sent[1]["body"])
        self.assertTrue(out["ok"])
        self.assertEqual(out["url"], "https://abc.trycloudflare.com/")
        self.assertEqual(_mod.load_url(self.base), out["url"])

    def test_save_rejects_bad_url(self) -> None:
        body = json.dumps({"url": "javascript:alert(1)"}).encode("utf-8")
        col = self._call(_http("/__connect/save", "POST"), body)
        self.assertEqual(col.sent[0]["status"], 400)
        self.assertFalse(json.loads(col.sent[1]["body"])["ok"])
        self.assertEqual(_mod.load_url(self.base), "")

    def test_clear_command(self) -> None:
        _mod.save_url(self.base, "https://x.example")
        col = self._call(_http("/__connect/clear", "POST"))
        self.assertTrue(json.loads(col.sent[1]["body"])["ok"])
        self.assertEqual(_mod.load_url(self.base), "")


class PrepareTests(unittest.TestCase):
    def test_prepare_wires_connect_module(self) -> None:
        prepare_spec = importlib.util.spec_from_file_location("android_prepare", BASE / "android" / "prepare.py")
        prepare = importlib.util.module_from_spec(prepare_spec)
        assert prepare_spec and prepare_spec.loader
        prepare_spec.loader.exec_module(prepare)
        self.assertIn("from android_connect import ConnectApp", prepare.MAIN_PY)
        self.assertIn("uvicorn.run(application, host=HOST, port=PORT", prepare.MAIN_PY)
        spec_text = (BASE / "android" / "buildozer.spec").read_text(encoding="utf-8")
        self.assertIn("--port=6573", spec_text)
        self.assertIn("source.include_exts = py", spec_text)
        self.assertIn("INTERNET", spec_text)
        prepared = (BASE / "android" / "app" / "android_connect.py")
        if prepared.exists():
            self.assertIn("class ConnectApp", prepared.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
