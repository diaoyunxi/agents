#!/usr/bin/env python3
"""桌面端 Release 资产更新的回归测试：分流、资产选择、下载、安装重启与优雅关停。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import git_update
import release_update
import updater
import ws_server

BASE = Path(__file__).resolve().parent.parent

MANIFEST = {"version": "0.1", "platform": "windows", "arch": "amd64",
            "asset_name": "agents-0.1-windows-amd64.exe", "repo": "diaoyunxi/agents"}
RELEASE = {
    "tag_name": "v0.2", "name": "0.2", "published_at": "2026-12-25T00:00:00Z",
    "html_url": "https://github.com/diaoyunxi/agents/releases/tag/v0.2",
    "assets": [
        {"name": "agents-0.2-windows-amd64.exe", "size": 1000,
         "browser_download_url": "https://example.com/agents-0.2-windows-amd64.exe"},
        {"name": "agents_0.2_arm64.deb", "size": 900,
         "browser_download_url": "https://example.com/agents_0.2_arm64.deb"},
    ],
}


class _Resp:
    def __init__(self, payload, headers=None) -> None:
        self._payload = payload
        self.headers = headers or {}

    def read(self, n=-1):
        if isinstance(self._payload, bytes):
            if n is None or n < 0:
                out, self._payload = self._payload, b""
                return out
            out, self._payload = self._payload[:n], self._payload[n:]
            return out
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_manifest_valid_and_invalid(self) -> None:
        self.assertIsNone(release_update.manifest(self.dir))
        (self.dir / "app_version.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
        self.assertEqual(release_update.manifest(self.dir)["platform"], "windows")
        (self.dir / "app_version.json").write_text("{bad", encoding="utf-8")
        self.assertIsNone(release_update.manifest(self.dir))
        (self.dir / "app_version.json").write_text('{"version":"1"}', encoding="utf-8")
        self.assertIsNone(release_update.manifest(self.dir))

    def test_version_compare(self) -> None:
        self.assertTrue(release_update.has_newer("0.1", "v0.2"))
        self.assertFalse(release_update.has_newer("0.2", "v0.2"))
        self.assertFalse(release_update.has_newer("0.3", "v0.2"))
        self.assertTrue(release_update.has_newer("0.1.0+dev.abcd", "v0.1"))
        self.assertTrue(release_update.has_newer("0.1.10", "v0.2"))

    def test_asset_suffix_and_selection(self) -> None:
        self.assertEqual(release_update.asset_suffix(MANIFEST), "windows-amd64.exe")
        self.assertEqual(release_update.asset_suffix(dict(MANIFEST, platform="linux", arch="arm64")),
                         "_arm64.deb")
        self.assertEqual(release_update.select_asset(RELEASE, MANIFEST)["name"],
                         "agents-0.2-windows-amd64.exe")
        self.assertEqual(release_update.select_asset(RELEASE, dict(MANIFEST, platform="linux",
                                                                  arch="arm64"))["name"],
                         "agents_0.2_arm64.deb")
        self.assertIsNone(release_update.select_asset(RELEASE, dict(MANIFEST, arch="arm64")))
        self.assertEqual(release_update.launcher("linux"), "/usr/bin/agents")
        self.assertEqual(release_update.launcher("windows"), "")


class InfoTests(unittest.TestCase):
    def setUp(self) -> None:
        release_update._cache.update({"ts": 0.0, "data": None, "ok": False})

    def test_info_release_shape(self) -> None:
        with patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "fetch_release", return_value=(RELEASE, "")):
            state = release_update.info()
        self.assertEqual(state["update_kind"], "release")
        self.assertTrue(state["has_update"])
        self.assertTrue(state["is_repo"])       # 前端仍按同一套字段渲染
        self.assertEqual(state["release_tag"], "v0.2")
        self.assertEqual(state["asset_name"], "agents-0.2-windows-amd64.exe")
        self.assertEqual(state["commits"][0]["hash"], "v0.2")

    def test_info_no_update_when_same_version(self) -> None:
        m = dict(MANIFEST, version="0.2")
        with patch.object(release_update, "manifest", return_value=m), \
             patch.object(release_update, "fetch_release", return_value=(RELEASE, "")):
            state = release_update.info()
        self.assertFalse(state["has_update"])
        self.assertEqual(state["fetched"], True)

    def test_info_api_failure_and_missing_asset(self) -> None:
        with patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "fetch_release", return_value=(None, "offline")):
            state = release_update.info()
        self.assertIn("offline", state["error"])
        self.assertFalse(state["has_update"])
        with patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "fetch_release", return_value=({"tag_name": "v0.3",
                                                                         "assets": []}, "")):
            state = release_update.info()
        self.assertIn("没有当前平台", state["error"])

    def test_fetch_release_cache_and_force(self) -> None:
        payload = _Resp(RELEASE)
        with patch.object(release_update.urllib.request, "urlopen", return_value=payload) as u:
            out, err = release_update.fetch_release("diaoyunxi/agents")
            self.assertEqual(out["tag_name"], "v0.2")
            self.assertEqual(err, "")
            release_update.fetch_release("diaoyunxi/agents")
            self.assertEqual(u.call_count, 1)
            release_update.fetch_release("diaoyunxi/agents", force=True)
            self.assertEqual(u.call_count, 2)
        req = u.call_args.args[0]
        self.assertTrue(req.full_url.startswith("https://api.github.com/repos/"))

    def test_git_info_delegates_to_release(self) -> None:
        with patch.object(git_update, "is_repo", return_value=False), \
             patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "fetch_release", return_value=(RELEASE, "")), \
             patch.object(git_update, "_updating", False):
            state = git_update.info()
        self.assertEqual(state["update_kind"], "release")
        self.assertTrue(state["has_update"])
        self.assertEqual(state["updating"], False)

    def test_plain_dir_without_manifest_still_errors(self) -> None:
        with patch.object(git_update, "is_repo", return_value=False), \
             patch.object(release_update, "manifest", return_value=None):
            state = git_update.info()
        self.assertEqual(state["update_kind"], "git")
        self.assertIn("不是 Git 仓库", state["error"])


class DownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_download_ok(self) -> None:
        body = b"x" * 2048
        resp = _Resp(body, {"Content-Length": str(len(body))})
        with patch.object(release_update.urllib.request, "urlopen", return_value=resp):
            path = release_update.download("https://example.com/a.exe", "a.exe", 0, self.dir)
        self.assertEqual(path.read_bytes(), body)
        self.assertEqual(path.parent.name, ".update_cache")
        self.assertFalse((self.dir / ".update_cache" / "a.exe.part").exists())
        release_update.clear_cache(self.dir)
        self.assertFalse(path.exists())

    def test_download_rejects_scheme_and_size_mismatch(self) -> None:
        with self.assertRaises(ValueError):
            release_update.download("http://example.com/a.exe", "a.exe", 0, self.dir)
        resp = _Resp(b"abc", {"Content-Length": "999"})
        with patch.object(release_update.urllib.request, "urlopen", return_value=resp), \
             self.assertRaises(ValueError):
            release_update.download("https://example.com/a.exe", "a.exe", 0, self.dir)
        self.assertFalse((self.dir / ".update_cache" / "a.exe.part").exists())

    def test_prepare_returns_launcher_for_linux(self) -> None:
        m = dict(MANIFEST, platform="linux", arch="arm64")
        with patch.object(release_update, "info", return_value={
                "has_update": True, "asset_url": "https://example.com/x.deb",
                "asset_name": "agents_0.2_arm64.deb", "asset_size": 10,
                "release_tag": "v0.2"}), \
             patch.object(release_update, "manifest", return_value=m), \
             patch.object(release_update, "download", return_value=Path("agents_0.2_arm64.deb")):
            out = release_update.prepare(self.dir)
        self.assertEqual(out["launcher"], "/usr/bin/agents")
        self.assertEqual(out["tag"], "v0.2")


class UpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.log = self.dir / ".updater.log"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_launch_restores_window(self) -> None:
        seen = {}

        class _P:
            pid = 42

        def fake_popen(cmd, **kw):
            seen.update({"cmd": cmd, "env": kw.get("env"), "flags": kw.get("creationflags")})
            return _P()

        with patch.dict("os.environ", {"AGENTS_NO_BROWSER": "1"}), \
             patch.object(updater.subprocess, "Popen", side_effect=fake_popen):
            updater._launch(self.dir, self.log)
        self.assertNotIn("AGENTS_NO_BROWSER", seen["env"])
        self.assertEqual(seen["env"]["AGENTS_UPDATED"], "1")
        self.assertEqual(seen["cmd"][0], updater.sys.executable)
        with patch.object(updater.subprocess, "Popen", side_effect=fake_popen):
            updater._launch(self.dir, self.log, launcher="/usr/bin/agents")
        self.assertEqual(seen["cmd"], ["/usr/bin/agents"])

    def test_install_release_commands(self) -> None:
        asset = self.dir / "a.exe"
        asset.write_bytes(b"x")
        calls = []

        def fake_run(cmd, cwd, timeout):
            calls.append(cmd)
            return 0, "ok"

        with patch.object(updater, "_run", side_effect=fake_run), \
             patch.object(updater.os, "name", "nt"):
            ok, _ = updater._install_release(asset, self.dir, self.log)
        self.assertTrue(ok)
        self.assertEqual(calls[0][1], "/S")
        self.assertFalse(any(x.startswith("/D=") for x in calls[0]))

        with patch.object(updater, "_run", side_effect=fake_run), \
             patch.object(updater.os, "name", "posix"), \
             patch.object(updater.os, "geteuid", return_value=1000, create=True):
            updater._install_release(asset, self.dir, self.log)
        self.assertEqual(calls[1][:3], ["pkexec", "dpkg", "-i"])

    def test_install_release_missing_asset(self) -> None:
        ok, msg = updater._install_release(self.dir / "nope.exe", self.dir, self.log)
        self.assertFalse(ok)
        self.assertIn("不存在", msg)

    def test_start_update_passes_release_flags(self) -> None:
        seen = {}

        class _P:
            pid = 7

        def fake_popen(cmd, **kw):
            seen["cmd"] = cmd
            return _P()

        git_update._updating = False
        asset = {"path": "agents_0.2_arm64.deb", "tag": "v0.2", "launcher": "/usr/bin/agents"}
        with patch.object(git_update.subprocess, "Popen", side_effect=fake_popen), \
             patch.object(git_update, "_server_port", return_value=6573):
            out = git_update.start_update(release_asset=asset)
        self.assertTrue(out["ok"])
        self.assertIn("--mode", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--mode") + 1], "release")
        self.assertIn("/usr/bin/agents", seen["cmd"])
        self.assertEqual(seen["cmd"][seen["cmd"].index("--tag") + 1], "v0.2")
        git_update._updating = False


class ApplyOpTests(unittest.TestCase):
    def setUp(self) -> None:
        registry = ws_server.ConnectionRegistry()
        tm = ws_server.ChatTaskManager(registry)
        self.shutdown_calls = []

        async def shutdown_all():
            self.shutdown_calls.append(True)

        sup = type("S", (), {"shutdown_all": staticmethod(shutdown_all)})()
        tm.set_supervisor(sup)
        self.dispatcher = ws_server.OperationDispatcher(registry, tm)
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()

    class _Conn:
        def __init__(self) -> None:
            self.frames = []

        async def send_json(self, frame) -> None:
            self.frames.append(frame)

    def _dispatch(self, op, data):
        conn = self._Conn()
        asyncio.run(self.dispatcher.dispatch(conn, op, data, "m1"))
        return conn.frames[-1] if conn.frames else {}

    def test_release_path_downloads_then_shuts_workers(self) -> None:
        asset = {"path": "agents-0.2-windows-amd64.exe", "tag": "v0.2", "platform": "windows", "launcher": ""}
        with patch.object(git_update, "is_repo", return_value=False), \
             patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "prepare", return_value=asset) as prep, \
             patch.object(git_update, "start_update", return_value={"ok": True}) as start, \
             patch("threading.Timer") as timer:
            frame = self._dispatch("update.apply", {})
        self.assertEqual(frame.get("op"), "ack", frame)
        prep.assert_called_once()
        self.assertEqual(start.call_args.args[0], 2.0)
        self.assertEqual(start.call_args.args[1], asset)
        self.assertEqual(self.shutdown_calls, [True])
        timer.return_value.start.assert_called_once()

    def test_prepare_failure_returns_error(self) -> None:
        with patch.object(git_update, "is_repo", return_value=False), \
             patch.object(release_update, "manifest", return_value=MANIFEST), \
             patch.object(release_update, "prepare", side_effect=ValueError("下载失败")), \
             patch("threading.Timer"):
            frame = self._dispatch("update.apply", {})
        self.assertEqual(frame.get("op"), "error", frame)
        self.assertIn("下载失败", frame["detail"])

    def test_git_path_unchanged(self) -> None:
        with patch.object(git_update, "is_repo", return_value=True), \
             patch.object(git_update, "start_update", return_value={"ok": True}) as start, \
             patch("threading.Timer"):
            frame = self._dispatch("update.apply", {})
        self.assertEqual(frame.get("op"), "ack", frame)
        self.assertEqual(start.call_args.args, (2.0, None))
        self.assertEqual(self.shutdown_calls, [True])


class PackagingContractTests(unittest.TestCase):
    def test_workflow_writes_manifest_and_syncs_copy(self) -> None:
        win = (BASE / ".github/workflows/windows.yml").read_text(encoding="utf-8")
        linux = (BASE / ".github/workflows/linux-deb.yml").read_text(encoding="utf-8")
        self.assertIn("app_version.json", win)
        self.assertIn("app_version.json", linux)
        self.assertIn('"platform": "linux"', linux)
        self.assertIn("cmp -s /usr/lib/agents/app_version.json", linux)
        self.assertIn("cp -a /usr/lib/agents/.", linux)
        self.assertIn(".update_cache/", (BASE / ".gitignore").read_text(encoding="utf-8"))
        self.assertIn("AGENTS_UPDATED", (BASE / "main.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
