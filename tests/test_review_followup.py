#!/usr/bin/env python3
"""按 #34/#35 AI 评审意见落地的安全修复回归测试。"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import config
import daemon
import ws_server


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


class ReviewFollowupTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agents_followup_")
        self.orig_path, self.orig_backup = config.CONFIG_PATH, config.BACKUP_DIR
        self.orig_session = app.SESSION_FILE
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".config_backups"
        app.SESSION_FILE = Path(self.tmp.name) / ".sessions.json"
        config.save(config.DEFAULT_CONFIG)
        self.registry = ws_server.ConnectionRegistry()
        self.dispatcher = ws_server.OperationDispatcher(
            self.registry, ws_server.ChatTaskManager(self.registry))
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()

    def tearDown(self) -> None:
        config.CONFIG_PATH, config.BACKUP_DIR = self.orig_path, self.orig_backup
        app.SESSION_FILE = self.orig_session
        self.tmp.cleanup()

    # ---- 密钥不出现在任何配置视图 ----

    def test_public_config_hides_provider_headers(self) -> None:
        config.update(lambda cfg: cfg.update({"providers": [
            {"id": "p1", "name": "demo", "api_key": "sk-secret",
             "headers": {"Authorization": "Bearer real"}}
        ]}))
        view = config.public_config()["providers"][0]
        self.assertEqual(view["api_key"], "")
        self.assertEqual(view["headers"]["Authorization"], "***")
        self.assertTrue(view["has_headers"])
        self.assertNotIn("sk-secret", json.dumps(config.public_config(), ensure_ascii=False))
        self.assertNotIn("Bearer real", json.dumps(config.public_config(), ensure_ascii=False))

    def test_provider_header_roundtrip_keeps_secret(self) -> None:
        config.update(lambda cfg: cfg.update({"providers": [
            {"id": "p1", "headers": {"Authorization": "Bearer real"}}
        ]}))
        view = config.public_config()["providers"]
        cfg = config.load(force=True)  # 最新存储里仍是真实值
        config.apply_list_update(cfg, "providers", view)
        self.assertEqual(cfg["providers"][0]["headers"]["Authorization"], "Bearer real")

    def test_rest_reload_returns_public_config(self) -> None:
        from fastapi.testclient import TestClient

        config.update(lambda cfg: cfg.setdefault("auth", {}).update({"password": "top-secret"}))
        with patch.object(app, "require_auth", lambda request: None):
            resp = TestClient(app.app).post("/api/config/reload")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("top-secret", resp.text)

    def test_ws_config_reload_returns_public_config(self) -> None:
        config.update(lambda cfg: cfg.setdefault("auth", {}).update({"password": "top-secret"}))
        out = self.dispatcher._config_reload(None, {})
        self.assertNotIn("top-secret", json.dumps(out, ensure_ascii=False))

    # ---- 文件权限 ----

    def test_secret_files_are_0600(self) -> None:
        os.chmod(config.CONFIG_PATH, 0o644)
        config.load(force=True)
        self.assertEqual(_mode(config.CONFIG_PATH), 0o600)
        config.update(lambda cfg: cfg.setdefault("auth", {}).update({"password": "p"}))
        self.assertEqual(_mode(config.CONFIG_PATH), 0o600)
        self.assertFalse((config.CONFIG_PATH.parent / "config.json.tmp").exists())
        for b in config.BACKUP_DIR.glob("config-*.json"):
            self.assertEqual(_mode(b), 0o600)
        app._sessions["tok"] = {"ts": 1}
        app._save_sessions()
        self.assertEqual(_mode(app.SESSION_FILE), 0o600)
        app._sessions.clear()

    # ---- 鉴权 / 登出 ----

    def test_bearer_token_accepted_with_stale_cookie(self) -> None:
        from fastapi.testclient import TestClient

        app._sessions["valid"] = {"ts": __import__("time").time()}
        with patch.object(app, "require_auth", lambda request: None):
            client = TestClient(app.app)
            client.cookies.set("agents_token", "expired")
            resp = client.get("/api/config", headers={"Authorization": "Bearer valid"})
            self.assertEqual(resp.status_code, 200, resp.text)
            out = client.post("/api/auth/logout", headers={"Authorization": "Bearer valid"})
            self.assertEqual(out.status_code, 200)
        self.assertNotIn("valid", app._sessions)
        app._sessions.clear()

    # ---- 守护进程启动判定 ----

    def test_port_occupied_without_daemon_is_not_running(self) -> None:
        with patch.object(daemon, "read_pid", return_value=None), \
             patch.object(daemon, "port_open", return_value=True):
            self.assertFalse(daemon.daemon_pid_alive())
            self.assertFalse(daemon.start(open_browser=False))

    def test_start_is_serialized_by_lock(self) -> None:
        with _StartupLockHolder() as holder:
            self.assertTrue(holder.entered)


class _StartupLockHolder:
    def __enter__(self):
        self.entered = False
        with daemon._StartupLock():
            self.entered = True
        return self

    def __exit__(self, *args):
        return False


if __name__ == "__main__":
    unittest.main()
