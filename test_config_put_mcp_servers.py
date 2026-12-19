#!/usr/bin/env python3
"""config.put / PUT /api/config 必须以数组语义保存 mcp_servers。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
import ws_server


SERVERS = [
    {"id": "mcp_1", "name": "demo", "command": "npx", "args": [], "env": {}, "cwd": "", "enabled": True},
]


class _Conn:
    async def send_json(self, frame: dict) -> None:
        return None


class ConfigPutMcpTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".config_backups"
        config.save(config.DEFAULT_CONFIG)
        registry = ws_server.ConnectionRegistry()
        self.dispatcher = ws_server.OperationDispatcher(registry, ws_server.ChatTaskManager(registry))
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_ws_config_put_saves_mcp_servers(self) -> None:
        asyncio.run(self.dispatcher.dispatch(_Conn(), "config.put", {"mcp_servers": SERVERS}, "m1"))
        self.assertEqual(config.get("mcp_servers"), SERVERS)

    def test_ws_config_put_rejects_non_object_array(self) -> None:
        async def call():
            await self.dispatcher.dispatch(_Conn(), "config.put", {"mcp_servers": ["bad"]}, "m2")

        asyncio.run(call())
        self.assertEqual(config.get("mcp_servers"), [])

    def test_rest_put_config_saves_mcp_servers(self) -> None:
        from fastapi.testclient import TestClient
        import app

        with patch.object(app, "require_auth", lambda request: None):
            client = TestClient(app.app)
            resp = client.put("/api/config", json={"mcp_servers": SERVERS, "compression": {"enabled": False}})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(config.get("mcp_servers"), SERVERS)
        self.assertFalse(config.get("compression.enabled"))


if __name__ == "__main__":
    unittest.main()
