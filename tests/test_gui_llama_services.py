#!/usr/bin/env python3
"""槽位服务地址注入：契约列槽、网页配置脱敏、适配器读地址、显式降级。"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
import ws_server
from gui_runtime.adapters import llama
from gui_runtime.bridge import GUIBridge
from gui_runtime.contracts import Contracts
from gui_runtime.runtime import Runtime

BASE = Path(__file__).resolve().parent.parent
ADDR = "http://127.0.0.1:8080"


class _Registry:
    def __init__(self) -> None:
        self.frames = []

    async def broadcast(self, event, conversation_id: str = "") -> None:
        self.frames.append((event, conversation_id))


class _Conn:
    def __init__(self) -> None:
        self.frames = []

    async def send_json(self, frame) -> None:
        self.frames.append(frame)


def _fake_get(services: dict):
    """按 gui_runtime.services 前缀注入地址，其余回落到真实配置。"""

    real = config.get

    def get(path, default=None):
        if path == "gui_runtime.services":
            return services
        if isinstance(path, str) and path.startswith("gui_runtime.services."):
            return services.get(path.rsplit(".", 1)[-1])
        return real(path, default)

    return get


class ContractServiceSlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.c = Contracts(BASE / "spec").load()

    def test_service_slots_come_from_contract(self) -> None:
        slots = self.c.service_slots()
        names = {s["slot"] for s in slots}
        self.assertEqual(names, {"backbone", "grounding", "planner", "reviewer",
                                "tts", "audio_upstream"})
        for s in slots:
            self.assertIn(s["loop"], ("fast", "slow", "offline"))
            m = self.c.manifest_for(s["slot"], s["adapter"])
            self.assertEqual(m["weights_or_service"]["source"], "external_service")
            self.assertTrue(m["known_limitations"])
        for item in self.c.resolve("real"):
            if item.get("service_adapter"):
                self.c.manifest_for(item["slot"], item["service_adapter"])

    def test_coordinate_conventions_convertible(self) -> None:
        spaces = {m["constraints"].get("coordinate_space")
                  for m in self.c.manifests if m["adapter"].startswith("gui_runtime.adapters.llama")}
        self.assertTrue({"normalized_1000", "pixels", None}.issuperset(spaces))
        self.assertEqual(self.c.protocol["coordinate"]["action_space"], "normalized_1000")


class ServiceConfigTests(unittest.TestCase):
    def test_service_reads_string_or_mapping(self) -> None:
        with patch("config.get", side_effect=_fake_get({"backbone": ADDR})):
            svc = llama.service("backbone")
            self.assertEqual(svc["base_url"], ADDR)
            self.assertEqual(svc["model"], "local-model")
        with patch("config.get", side_effect=_fake_get({"backbone": {"base_url": ADDR, "model": "gui"}})):
            self.assertEqual(llama.service("backbone")["model"], "gui")
        with patch("config.get", side_effect=_fake_get({"backbone": {"base_url": "ftp://x"}})):
            self.assertIsNone(llama.service("backbone"))

    def test_public_config_hides_api_key(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_path, self.orig_backup = config.CONFIG_PATH, config.BACKUP_DIR
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".backups"
        config.save(config.DEFAULT_CONFIG)
        try:
            config.update(lambda cfg: cfg["gui_runtime"].update(
                {"services": {"backbone": {"base_url": ADDR, "api_key": "s3cr3t"}}}))
            view = config.public_config()["gui_runtime"]["services"]["backbone"]
            self.assertEqual(view["api_key"], "")
            self.assertTrue(view["has_api_key"])
            self.assertEqual(config.get("gui_runtime.services.backbone")["api_key"], "s3cr3t")
        finally:
            config.CONFIG_PATH, config.BACKUP_DIR = self.orig_path, self.orig_backup
            self.tmp.cleanup()


class AssemblyTests(unittest.TestCase):
    def test_no_address_keeps_default_adapter(self) -> None:
        with patch("config.get", side_effect=_fake_get({})):
            rt = Runtime(Contracts(BASE / "spec").load(), profile="real", base_dir=BASE)
            self.assertNotIsInstance(rt.adapters["backbone"], llama.LlamaBackbone)
            self.assertEqual(rt.adapters["backbone"].manifest["constraints"]["coordinate_space"],
                             "normalized_1000")

    def test_address_swaps_adapter_and_manifest(self) -> None:
        services = {s["slot"]: ADDR for s in Contracts(BASE / "spec").load().service_slots()}
        with patch("config.get", side_effect=_fake_get(services)):
            rt = Runtime(Contracts(BASE / "spec").load(), profile="real", base_dir=BASE)
            self.assertIsInstance(rt.adapters["backbone"], llama.LlamaBackbone)
            self.assertIsInstance(rt.adapters["grounding"], llama.LlamaGrounding)
            self.assertEqual(rt.adapters["backbone"].manifest["adapter"],
                             "gui_runtime.adapters.llama:LlamaBackbone")
            self.assertEqual(rt.adapters["grounding"].manifest["constraints"]["coordinate_space"],
                             "pixels")
            self.assertEqual(rt.adapters["backbone"].svc["base_url"], ADDR)
            self.assertEqual(rt.profile, "real")

    def test_mock_profile_never_uses_services(self) -> None:
        services = {s["slot"]: ADDR for s in Contracts(BASE / "spec").load().service_slots()}
        with patch("config.get", side_effect=_fake_get(services)):
            rt = Runtime(Contracts(BASE / "spec").load(), profile="mock", base_dir=BASE)
            self.assertNotIsInstance(rt.adapters["backbone"], llama.LlamaBackbone)


class _Resp:
    def __init__(self, payload) -> None:
        self._payload = payload

    def read(self):
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AdapterCallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.services = {s["slot"]: ADDR for s in Contracts(BASE / "spec").load().service_slots()}
        self.patcher = patch("config.get", side_effect=_fake_get(self.services))
        self.patcher.start()
        self.rt = Runtime(Contracts(BASE / "spec").load(), profile="real", base_dir=BASE)
        self.rt.adapters["screen_upstream"].last_image = "data:image/png;base64,AAAA"

    def tearDown(self) -> None:
        self.patcher.stop()

    def test_backbone_returns_action_blocks_with_schema(self) -> None:
        payload = {"choices": [{"message": {"content": json.dumps({"action_blocks": [
            {"phase": "ready", "type": "click", "x": 500, "y": 500, "text": "", "keys": ""}]})}}]}
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(payload)) as u:
            out = self.rt.adapters["backbone"].produce({"structured_tokens": {}})
        self.assertEqual(out["action_blocks"][0]["phase"], "ready")
        self.assertEqual(out["self_report"], "")
        body = json.loads(u.call_args.args[0].data.decode("utf-8"))
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertEqual(body["messages"][0]["role"], "system")
        self.assertIn("image_url", [p["type"] for p in body["messages"][1]["content"]])

    def test_grounding_evidence_uses_unified_clock(self) -> None:
        payload = {"choices": [{"message": {"content": json.dumps(
            {"bbox": [10, 20, 30, 40], "label": "按钮", "target_found": True})}}]}
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(payload)):
            ev = self.rt.adapters["grounding"].produce({"screen_frames": []})["grounding_evidence"]
        self.assertTrue(ev["independent"])
        self.assertTrue(ev["verified"])
        self.assertIsNotNone(ev["ts_ref"])
        collected = self.rt.sync_evidence.collect(ev)
        self.assertIsNotNone(collected)
        self.assertEqual(collected.source, "independent")

    def test_failure_is_explicitly_degraded(self) -> None:
        with patch.object(llama.urllib.request, "urlopen", side_effect=OSError("down")):
            out = self.rt.adapters["backbone"].produce({})
        self.assertEqual(out["action_blocks"], [])
        self.assertTrue(any("chat_failed" in m for m in
                            self.rt.adapters["backbone"].degraded_marks))

    def test_speak_calls_service(self) -> None:
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp({})) as u:
            out = self.rt.speak("你好")
        self.assertEqual(len(out["speech_stream"]), 1)
        self.assertTrue(out["speech_stream"][0]["cancelable"])
        self.assertTrue(u.call_args.args[0].full_url.endswith("/v1/audio/speech"))

    def test_sidecar_slots_are_consumed(self) -> None:
        payload = {"choices": [{"message": {"content": json.dumps(
            {"nodes": [{"id": "n1", "goal": "子目标"}], "branches": [],
             "verified": True, "detail": "分支一致"})}}]}
        emitted = []
        self.rt.emit = lambda e: emitted.append(e)
        with patch.object(llama.urllib.request, "urlopen", return_value=_Resp(payload)):
            self.rt.start("目标")
            state = self.rt.finish(independent={"independent": True, "verified": True,
                                                "ts_ref": self.rt.clock.now()})
        self.assertEqual(state, "verified_success")
        finished = [e for e in emitted if e.get("kind") == "finished"]
        self.assertEqual(len(finished), 1)
        self.assertTrue(finished[0]["branch_evidence"]["verified"])
        # planner 旁路与 reviewer 旁路都只从控制流视图取输入，不碰屏幕派生字段
        graph = self.rt.board.read("execution_graph", "slow")
        self.assertTrue(graph["generated_before_screen_derived"])
        self.assertTrue(any(n.get("service_sidecar") for n in graph["nodes"]))
        self.assertEqual(len(graph["branches"]), 1)


class WebSocketConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.orig_path, self.orig_backup = config.CONFIG_PATH, config.BACKUP_DIR
        config.CONFIG_PATH = Path(self.tmp.name) / "config.json"
        config.BACKUP_DIR = Path(self.tmp.name) / ".backups"
        config.save(config.DEFAULT_CONFIG)
        registry = ws_server.ConnectionRegistry()
        self.dispatcher = ws_server.OperationDispatcher(registry, ws_server.ChatTaskManager(registry))
        self.dispatcher._HANDLERS = self.dispatcher._build_handlers()

    def tearDown(self) -> None:
        config.CONFIG_PATH, config.BACKUP_DIR = self.orig_path, self.orig_backup
        self.tmp.cleanup()

    async def _dispatch(self, op, data):
        conn = _Conn()
        await self.dispatcher.dispatch(conn, op, data, "m1")
        return conn.frames[-1] if conn.frames else {}

    def _put(self, services):
        return asyncio.run(self._dispatch("config.put", {"gui_runtime": {"services": services}}))

    def test_services_saved_and_redacted_resubmit_keeps_key(self) -> None:
        frame = self._put({"backbone": {"base_url": ADDR, "model": "gui", "api_key": "k1"}})
        self.assertEqual(frame.get("op"), "ack", frame)
        stored = config.get("gui_runtime.services")
        self.assertEqual(stored["backbone"]["base_url"], ADDR)
        self.assertEqual(stored["backbone"]["api_key"], "k1")
        view = config.public_config()["gui_runtime"]["services"]
        self.assertEqual(view["backbone"]["api_key"], "")
        self._put(view)
        self.assertEqual(config.get("gui_runtime.services.backbone")["api_key"], "k1")

    def test_unregistered_slot_and_bad_url_rejected(self) -> None:
        frame = self._put({"not_a_slot": ADDR})
        self.assertEqual(frame.get("op"), "error", frame)
        frame = self._put({"backbone": "ftp://x"})
        self.assertEqual(frame.get("op"), "error", frame)
        self.assertEqual(config.get("gui_runtime.services"), {})

    def test_enabled_flag_untouched_by_services_save(self) -> None:
        config.update(lambda cfg: cfg["gui_runtime"].update({"enabled": True, "profile": "real"}))
        self._put({"reviewer": ADDR})
        self.assertTrue(config.get("gui_runtime.enabled"))
        self.assertEqual(config.get("gui_runtime.profile"), "real")

    def test_gui_services_op_lists_contract_slots(self) -> None:
        registry = _Registry()
        bridge = GUIBridge(registry, base_dir=BASE)
        with patch("ws_server.get_gui_bridge", return_value=bridge):
            frame = asyncio.run(self._dispatch("gui.services", {}))
        self.assertEqual(frame.get("op"), "ack", frame)
        names = {s["slot"] for s in frame["data"]["slots"]}
        self.assertIn("backbone", names)
        self.assertIn("grounding", names)
        for s in frame["data"]["slots"]:
            self.assertIn("base_url", s)
            self.assertIn("loop", s)


if __name__ == "__main__":
    unittest.main()
