#!/usr/bin/env python3
"""config.put / PUT /api/config 必须以数组语义保存 mcp_servers。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app
import config
import mcp_manager
import ws_server


SERVERS = [
    {"id": "mcp_1", "name": "demo", "command": "npx", "args": [], "env": {}, "cwd": "", "enabled": True},
]


class _Conn:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def send_json(self, frame: dict) -> None:
        self.frames.append(frame)


class ConfigPutMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_config_path = config.CONFIG_PATH
        self.orig_backup_dir = config.BACKUP_DIR
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".config_backups"
        config.save(config.DEFAULT_CONFIG)
        registry = ws_server.ConnectionRegistry()
        self.dispatcher = ws_server.OperationDispatcher(registry, ws_server.ChatTaskManager(registry))
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()
        self._orig_connections = dict(mcp_manager._connections)
        mcp_manager._connections.clear()

    def tearDown(self) -> None:
        mcp_manager._connections.clear()
        mcp_manager._connections.update(self._orig_connections)
        # 必须恢复原路径，否则后续测试会往已删除的临时目录读写配置
        config.CONFIG_PATH = self.orig_config_path
        config.BACKUP_DIR = self.orig_backup_dir
        self.tmp.cleanup()

    def _disk_servers(self):
        return json.loads(config.CONFIG_PATH.read_text(encoding="utf-8")).get("mcp_servers")

    async def _dispatch(self, op: str, data: dict):
        conn = _Conn()
        await self.dispatcher.dispatch(conn, op, data, "m1")
        return conn.frames[-1] if conn.frames else {}

    # ---- 保存与落盘 ----

    def test_ws_config_put_saves_mcp_servers(self) -> None:
        frame = asyncio.run(self._dispatch("config.put", {"mcp_servers": SERVERS}))
        self.assertEqual(frame.get("op"), "ack", frame)
        # 不能只看内存缓存：必须从磁盘文件验证确实落盘
        self.assertEqual(self._disk_servers(), SERVERS)
        self.assertEqual(config.load(force=True).get("mcp_servers"), SERVERS)

    def test_rest_put_config_saves_mcp_servers(self) -> None:
        from fastapi.testclient import TestClient

        with patch.object(app, "require_auth", lambda request: None):
            client = TestClient(app.app)
            resp = client.put("/api/config", json={"mcp_servers": SERVERS, "compression": {"enabled": False}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._disk_servers(), SERVERS)
        self.assertFalse(config.load(force=True).get("compression", {}).get("enabled"))

    # ---- 非法输入必须返回错误 ----

    def test_ws_config_put_rejects_non_object_array(self) -> None:
        frame = asyncio.run(self._dispatch("config.put", {"mcp_servers": ["bad"]}))
        self.assertEqual(frame.get("op"), "error", frame)
        self.assertEqual(self._disk_servers(), [])

    def test_rest_put_config_rejects_non_object_array(self) -> None:
        from fastapi.testclient import TestClient

        with patch.object(app, "require_auth", lambda request: None):
            client = TestClient(app.app)
            resp = client.put("/api/config", json={"mcp_servers": ["bad"]})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self._disk_servers(), [])

    def test_ws_rejects_non_mapping_headers(self) -> None:
        bad = [{"id": "mcp_1", "name": "demo", "command": "npx", "headers": ["not", "a", "dict"]}]
        frame = asyncio.run(self._dispatch("config.put", {"mcp_servers": bad}))
        self.assertEqual(frame.get("op"), "error", frame)
        self.assertIn("headers", frame.get("detail", ""))
        self.assertEqual(self._disk_servers(), [])
        # public_config 也必须仍能正常读取
        self.assertIsInstance(config.public_config().get("mcp_servers"), list)

    def test_rest_rejects_non_mapping_headers(self) -> None:
        from fastapi.testclient import TestClient

        bad = [{"id": "mcp_1", "name": "demo", "command": "npx", "headers": None}]
        with patch.object(app, "require_auth", lambda request: None):
            client = TestClient(app.app)
            resp = client.put("/api/config", json={"mcp_servers": bad})
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(self._disk_servers(), [])

    def test_ws_rejects_duplicate_server_ids(self) -> None:
        dup = [
            {"id": "mcp_1", "name": "a", "command": "npx"},
            {"id": "mcp_1", "name": "b", "command": "python"},
        ]
        frame = asyncio.run(self._dispatch("config.put", {"mcp_servers": dup}))
        self.assertEqual(frame.get("op"), "error", frame)
        self.assertIn("重复", frame.get("detail", ""))
        self.assertEqual(self._disk_servers(), [])

    # ---- public_config 回写不能丢凭据 ----

    def test_redacted_resubmit_keeps_secrets(self) -> None:
        secret = {"TOKEN": "s3cr3t"}
        headers = {"Authorization": "Bearer real"}
        stored = [{"id": "mcp_1", "name": "demo", "command": "npx", "env": secret,
                   "headers": headers, "enabled": True}]
        config.update(lambda cfg: cfg.update({"mcp_servers": stored}))
        view = config.public_config()["mcp_servers"]
        self.assertNotIn("env", view[0])
        self.assertEqual(view[0]["headers"]["Authorization"], "***")

        frame = asyncio.run(self._dispatch("config.put", {"mcp_servers": view}))
        self.assertEqual(frame.get("op"), "ack", frame)
        self.assertEqual(self._disk_servers()[0]["env"], secret)
        self.assertEqual(self._disk_servers()[0]["headers"], headers)

    def test_latest_secret_survives_stale_snapshot(self) -> None:
        """另一客户端改了凭据后，旧快照回写不能把最新值覆盖掉。"""

        old = [{"id": "mcp_1", "name": "demo", "command": "npx", "headers": {"Authorization": "***"}}]
        config.update(lambda cfg: cfg.update({"mcp_servers": [
            {"id": "mcp_1", "name": "demo", "command": "npx", "headers": {"Authorization": "Bearer new"}}
        ]}))
        asyncio.run(self._dispatch("config.put", {"mcp_servers": old}))
        self.assertEqual(self._disk_servers()[0]["headers"]["Authorization"], "Bearer new")

    # ---- 禁用/删除后关闭连接 ----

    def test_disabled_or_removed_connections_are_closed(self) -> None:
        stack = AsyncMock()
        mcp_manager._connections["mcp_1"] = {"stack": stack, "session": object(),
                                             "tools": [], "closed": False, "error": ""}
        asyncio.run(self._dispatch("config.put", {"mcp_servers": [
            {"id": "mcp_1", "name": "demo", "command": "npx", "enabled": False}
        ]}))
        stack.aclose.assert_awaited_once()
        self.assertTrue(mcp_manager._connections["mcp_1"]["closed"])


if __name__ == "__main__":
    unittest.main()
