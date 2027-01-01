#!/usr/bin/env python3
"""实时桌面「可配置 / 可使用」回归：配置合并、热装配、主干出块、探活与订阅。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import config
import ws_server
from gui_runtime.adapters import llama
from gui_runtime.bridge import GUIBridge
from gui_runtime.contracts import Contracts

BASE = Path(__file__).resolve().parent.parent
ADDR = "http://127.0.0.1:8080"
SLOTS = {s["slot"] for s in Contracts(BASE / "spec").load().service_slots()}


class _Registry:
    def __init__(self) -> None:
        self.frames: list = []

    async def broadcast(self, event, conversation_id: str = "") -> None:
        self.frames.append((event, conversation_id))


class _Conn:
    def __init__(self) -> None:
        self.frames: list = []
        self.subscriptions: set = set()

    async def send_json(self, frame) -> None:
        self.frames.append(frame)


class _Resp:
    def __init__(self, payload: dict, status: int = 200) -> None:
        self._payload, self.status = payload, status
        self.headers: dict = {}

    def read(self, n: int = -1) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class ConfigMergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_path, self.orig_backup = config.CONFIG_PATH, config.BACKUP_DIR
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".backups"
        config.save(config.DEFAULT_CONFIG)
        config.update(lambda cfg: cfg["gui_runtime"].update({"services": {
            "backbone": {"base_url": ADDR, "model": "gui", "api_key": "s3cr3t", "timeout": 9.0},
            "grounding": {"base_url": ADDR + "2", "model": "gr"}}}))

    def tearDown(self) -> None:
        config.CONFIG_PATH, config.BACKUP_DIR = self.orig_path, self.orig_backup
        self.tmp.cleanup()

    def test_single_slot_put_keeps_other_slots_and_secret(self) -> None:
        out = config.normalize_gui_services(
            {"grounding": {"base_url": ADDR + "3", "model": "gr2"}}, SLOTS)
        self.assertIn("backbone", out)
        self.assertEqual(out["backbone"]["api_key"], "s3cr3t")
        self.assertEqual(out["backbone"]["timeout"], 9.0)
        self.assertEqual(out["grounding"]["base_url"], ADDR + "3")

    def test_timeout_absent_keeps_old(self) -> None:
        out = config.normalize_gui_services(
            {"backbone": {"base_url": ADDR, "timeout": ""}}, SLOTS)
        self.assertEqual(out["backbone"]["timeout"], 9.0)

    def test_clear_api_key(self) -> None:
        out = config.normalize_gui_services(
            {"backbone": {"base_url": ADDR, "clear_api_key": True}}, SLOTS)
        self.assertEqual(out["backbone"]["api_key"], "")
        self.assertNotIn("clear_api_key", out["backbone"])
        self.assertEqual(out["grounding"]["base_url"], ADDR + "2")

    def test_unknown_slot_rejected(self) -> None:
        with self.assertRaises(ValueError):
            config.normalize_gui_services({"not_a_slot": ADDR}, SLOTS)


class _RuntimeFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_path, self.orig_backup = config.CONFIG_PATH, config.BACKUP_DIR
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".backups"
        config.save(config.DEFAULT_CONFIG)
        self.contracts = Contracts(BASE / "spec").load()
        self.registry = _Registry()
        self.bridge = GUIBridge(self.registry, BASE)

    def tearDown(self) -> None:
        config.CONFIG_PATH, config.BACKUP_DIR = self.orig_path, self.orig_backup
        self.tmp.cleanup()

    def _put(self, services: dict) -> None:
        config.update(lambda cfg: cfg["gui_runtime"].update({"services": services}))

    def _start(self, cid: str = "c1", profile: str = "real") -> None:
        self.bridge.start(cid, profile=profile, goal="目标")

    def _backbone(self, cid: str = "c1") -> dict:
        return next(x for x in self.bridge.status(cid)["slots"] if x["slot"] == "backbone")


class HotAssemblyTests(_RuntimeFixture):
    def test_runtime_add_remove_service_without_restart(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start()
        self.assertTrue(self._backbone()["service"])
        self.assertTrue(self._backbone()["configured"])

        self._put({"backbone": {"base_url": ""}})
        self.bridge.sync("c1")
        self.assertFalse(self._backbone()["service"])
        self.assertEqual(self._backbone()["entry"], "gui_runtime.adapters.real:RealBackbone")

        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self.bridge.sync("c1")
        self.assertTrue(self._backbone()["service"])
        events = ([e for e, _ in self.registry.frames if e.get("kind") == "services_changed"]
                  or [e for e in self.bridge._offline_events if e.get("kind") == "services_changed"])
        self.assertEqual(len(events), 2)
        self.assertEqual(events[-1]["changed"], ["backbone"])

    def test_config_put_syncs_bridge(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        dispatcher = ws_server.OperationDispatcher(
            ws_server.ConnectionRegistry(), ws_server.ChatTaskManager(ws_server.ConnectionRegistry()))
        dispatcher._HANDLERS = dispatcher._build_handlers()
        conn = _Conn()
        with patch("ws_server.get_gui_bridge", return_value=self.bridge):
            asyncio.run(dispatcher.dispatch(conn, "config.put", {"gui_runtime": {"enabled": True}}, "m1"))
        self.assertEqual(self.bridge.sync(), {"synced": {}})

    def test_mock_profile_never_swaps(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start(profile="mock")
        self.assertEqual(self.bridge.sync("c1")["synced"], {"c1": []})
        self.assertFalse(self._backbone()["service"])

    def test_gate_and_blackboard_untouched_by_refresh(self) -> None:
        self._start()
        before = (self.bridge._runtime("c1").gate, self.bridge._runtime("c1").board)
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self.bridge.sync("c1")
        after = (self.bridge._runtime("c1").gate, self.bridge._runtime("c1").board)
        self.assertIs(before[0], after[0])
        self.assertIs(before[1], after[1])


class GenerateActionsTests(_RuntimeFixture):
    def _chat_payload(self, blocks: list) -> dict:
        return {"choices": [{"message": {"content": json.dumps({"action_blocks": blocks})}}]}

    def test_service_backbone_produces_real_blocks(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start()
        blocks = [{"phase": "ready", "type": "click", "x": 500, "y": 500, "text": "", "keys": ""}]
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(self._chat_payload(blocks))):
            out = self.bridge.plan("c1", "点按钮")
        self.assertTrue(out["ok"])
        self.assertEqual(out["actions"][0]["phase"], "ready")
        self.assertEqual(out["entry"], "gui_runtime.adapters.llama:LlamaBackbone")

    def test_invalid_blocks_filtered(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start()
        good = {"phase": "delta", "type": "move", "x": 500, "y": 500, "text": "", "keys": ""}
        bad = [good, {"phase": "nope", "type": "move", "x": 1, "y": 1},
               {"phase": "ready", "type": "click", "x": "500", "y": 1},
               {"phase": "ready", "type": "click", "x": float("inf"), "y": 1},
               None, 7]
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(self._chat_payload(bad))):
            out = self.bridge.plan("c1", "目标")
        self.assertEqual(out["actions"], [{"phase": "delta", "type": "move", "x": 500,
                                          "y": 500, "text": "", "keys": ""}])

    def test_provider_blocks_feed_real_backbone(self) -> None:
        self._start()
        rt = self.bridge._runtime("c1")
        self.bridge.push_model_blocks("c1", [{"phase": "begin", "type": "move",
                                              "x": 100, "y": 100, "text": "", "keys": ""}])
        out = rt.generate_actions("目标")
        self.assertEqual(len(out["action_blocks"]), 1)
        self.assertEqual(out["entry"], "gui_runtime.adapters.real:RealBackbone")

    def test_generated_actions_pass_gate(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start()
        blocks = [{"phase": "begin", "type": "move", "x": 500, "y": 500, "text": "", "keys": ""}]
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(self._chat_payload(blocks))):
            actions = self.bridge.plan("c1", "目标")["actions"]
        out = self.bridge.action("c1", actions[0])
        self.assertEqual(out["decision"], "ALLOW")
        self.assertEqual(out["converted"], (500.0, 500.0))


class ProbeTests(_RuntimeFixture):
    def test_test_service_ok_and_errors(self) -> None:
        self._put({"backbone": {"base_url": ADDR, "api_key": "k", "timeout": 3.0}})
        with patch("gui_runtime.bridge.urllib.request.urlopen", return_value=_Resp({"data": []})) as u:
            out = self.bridge.test_service("backbone")
        self.assertTrue(out["ok"])
        self.assertEqual(u.call_args.args[0].get_header("Authorization"), "Bearer k")
        self.assertTrue(out["latency_ms"] >= 0)
        # 鉴权失败：地址可达但凭据不对
        with patch("gui_runtime.bridge.urllib.request.urlopen",
                   side_effect=urllib.error.HTTPError(ADDR, 401, "Unauthorized", {}, None)):
            out = self.bridge.test_service("backbone")
        self.assertTrue(out["ok"])
        self.assertIn("凭据", out["detail"])
        # 连接失败
        with patch("gui_runtime.bridge.urllib.request.urlopen", side_effect=OSError("down")):
            out = self.bridge.test_service("backbone")
        self.assertFalse(out["ok"])
        self.assertIn("连接失败", out["detail"])
        self.assertEqual(self.bridge.test_service("nope")["ok"], False)
        self.assertEqual(self.bridge.test_service("grounding")["detail"], "未填写服务地址")

    def test_status_includes_slot_report(self) -> None:
        self._start()
        st = self.bridge.status("c1")
        self.assertTrue(st["active"])
        self.assertTrue(any("degraded_marks" in s for s in st["slots"]))
        self.assertIn("pending_ask", st)

    def test_plan_when_not_started(self) -> None:
        self.assertFalse(self.bridge.plan("missing", "目标")["ok"])


class DispatcherTests(_RuntimeFixture):
    def setUp(self) -> None:
        super().setUp()
        registry = ws_server.ConnectionRegistry()
        self.dispatcher = ws_server.OperationDispatcher(registry, ws_server.ChatTaskManager(registry))
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()

    async def _call(self, op, data, conn=None):
        conn = conn or _Conn()
        await self.dispatcher.dispatch(conn, op, data, "m1")
        return (conn.frames[-1] if conn.frames else {}), conn

    def test_gui_start_subscribes(self) -> None:
        config.update(lambda cfg: cfg["gui_runtime"].update({"enabled": True}))
        with patch("ws_server.get_gui_bridge", return_value=self.bridge):
            frame, conn = asyncio.run(self._call("gui.start", {"conversation_id": "c9"}))
        self.assertEqual(frame["op"], "ack")
        self.assertIn("c9", conn.subscriptions)

    def test_plan_and_test_registered(self) -> None:
        for op in ("gui.plan", "gui.test", "gui.model", "gui.services"):
            self.assertIn(op, self.dispatcher._HANDLERS)

    def test_ws_plan_service_path(self) -> None:
        config.update(lambda cfg: cfg["gui_runtime"].update({"enabled": True}))
        self._put({"backbone": {"base_url": ADDR, "model": "gui"}})
        self._start("c9")
        payload = {"choices": [{"message": {"content": json.dumps({"action_blocks": [
            {"phase": "begin", "type": "move", "x": 500, "y": 500, "text": "", "keys": ""}]})}}]}
        with patch("ws_server.get_gui_bridge", return_value=self.bridge), \
             patch.object(llama.urllib.request, "urlopen", return_value=_Resp(payload)):
            frame, _ = asyncio.run(self._call("gui.plan", {"conversation_id": "c9", "goal": "目标"}))
        self.assertEqual(frame["op"], "ack")
        self.assertEqual(frame["data"]["source"], "service")
        self.assertEqual(frame["data"]["blocks"], 1)
        self.assertEqual(frame["data"]["actions"][0]["type"], "move")

    def test_ws_plan_fallback_reason(self) -> None:
        config.update(lambda cfg: cfg["gui_runtime"].update({"enabled": True}))
        self._start("c9")
        with patch("ws_server.get_gui_bridge", return_value=self.bridge), \
             patch("ws_server.ai_client._resolve_active_provider_model", return_value=(None, None)):
            frame, _ = asyncio.run(self._call("gui.plan", {"conversation_id": "c9"}))
        self.assertEqual(frame["op"], "ack")
        self.assertEqual(frame["data"]["blocks"], 0)
        self.assertIn("未配置", frame["data"]["reason"])


class FrontendWiringTests(unittest.TestCase):
    def test_mode_uses_plan_and_refreshes_config(self) -> None:
        s = (BASE / "web/js/gui_mode.js").read_text(encoding="utf-8")
        self.assertIn("ws.call('gui.plan'", s)
        self.assertIn("ws.on('config.changed', function () { refreshConfig(); })", s)
        self.assertIn("actions.forEach", s)
        self.assertNotIn("x: 500, y: 500", s)   # 不再写死坐标
        self.assertIn("gui.status", s)
        self.assertIn("service_error", s)
        self.assertIn("services_changed", s)

    def test_settings_exposes_secret_timeout_and_probe(self) -> None:
        s = (BASE / "web/js/settings.js").read_text(encoding="utf-8")
        for token in ("gsKey_", "gsTimeout_", "gui.test", "clear_api_key", "测试连接", "清除密钥"):
            self.assertIn(token, s)


if __name__ == "__main__":
    unittest.main()
