"""进行中窗口与动作高亮链路的回归测试。

覆盖：显示字段随动作下发、服务端统一时钟注入 ts_ref、real overlay 槽的
契约装配与显式降级、桌面桥能力探测与失败不抛、conformance 仍全过。
"""

from __future__ import annotations

import asyncio
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent

from gui_runtime.bridge import GUIBridge  # noqa: E402
from gui_runtime.conformance.runner import ConformanceRunner  # noqa: E402
from gui_runtime.contracts import Contracts  # noqa: E402
from gui_runtime.runtime import Runtime  # noqa: E402


class _Registry:
    def __init__(self) -> None:
        self.frames: list[dict] = []

    async def broadcast(self, frame: dict, cid: str) -> None:
        self.frames.append(frame)


class TestActionHighlight(unittest.TestCase):
    def test_action_event_carries_highlight_fields(self) -> None:
        events: list[dict] = []
        c = Contracts(BASE / "spec").load()
        rt = Runtime(c, profile="mock", base_dir=BASE, emit=events.append)
        rt.start("目标")
        out = rt.step({"type": "move", "phase": "begin", "x": 500, "y": 500,
                       "ts_ref": rt.clock.now()})
        self.assertTrue(out["ok"], out)
        acts = [e for e in events if e.get("kind") == "action"]
        self.assertEqual(len(acts), 1)
        ev = acts[0]
        for key in ("x", "y", "ts_ref", "decision", "phase", "type", "task_id",
                    "instruction_version", "converted", "degraded"):
            self.assertIn(key, ev)
        self.assertEqual(ev["decision"], "ALLOW")
        self.assertIsNotNone(ev["ts_ref"])  # 高亮轨迹依赖统一时序

    def test_expired_command_emits_no_highlight(self) -> None:
        events: list[dict] = []
        rt = Runtime(Contracts(BASE / "spec").load(), profile="mock",
                     base_dir=BASE, emit=events.append)
        rt.start("目标")
        out = rt.step({"type": "click", "phase": "ready", "x": 10, "y": 10,
                       "ts_ref": rt.clock.now() - 10 ** 7})
        self.assertTrue(out.get("dropped"))
        self.assertFalse([e for e in events if e.get("kind") == "action"])

    def test_bridge_injects_unified_clock_ts_ref(self) -> None:
        async def main() -> tuple[dict, list[dict]]:
            reg = _Registry()
            bridge = GUIBridge(reg, base_dir=BASE)
            bridge.start("c1", profile="mock", goal="目标")
            out = bridge.action("c1", {"type": "move", "phase": "begin", "x": 500, "y": 500})
            await asyncio.sleep(0.05)
            return out, reg.frames

        out, frames = asyncio.run(main())
        self.assertTrue(out["ok"], out)  # 客户端不带 ts_ref 也不再被丢弃
        acts = [f for f in frames if f.get("kind") == "action"]
        self.assertEqual(len(acts), 1)
        self.assertIsNotNone(acts[0]["ts_ref"])
        self.assertEqual(acts[0]["conversation_id"], "c1")


class TestOverlayContract(unittest.TestCase):
    def test_real_overlay_manifest_is_declared(self) -> None:
        c = Contracts(BASE / "spec").load()
        slot = next(s for s in c.slots if s["slot"] == "overlay")
        self.assertIn("real_adapter", slot)
        m = c.manifest_for("overlay", slot["real_adapter"])
        self.assertEqual(m["adapter"], slot["real_adapter"])
        self.assertEqual(m["constraints"]["coordinate_space"], "normalized_1000")
        self.assertTrue(m["known_limitations"])

    def test_real_profile_assembles_overlay_slot(self) -> None:
        c = Contracts(BASE / "spec").load()
        rt = Runtime(c, profile="real", base_dir=BASE)
        self.assertIn("overlay", rt.adapters)
        self.assertIn(rt.adapters["overlay"].status, ("available", "degraded", "absent"))
        # 不可用槽必须有可追踪标记，不静默假设可用
        if rt.adapters["overlay"].status != "available":
            self.assertTrue(any("overlay" in m for m in rt.degraded_marks))

    def test_overlay_capability_passes_conformance(self) -> None:
        report = ConformanceRunner(spec_dir=BASE / "spec", base_dir=BASE).run_all()
        self.assertTrue(report["summary"]["all_pass"], report["summary"])


class TestDesktopBridge(unittest.TestCase):
    def test_capability_and_api_are_safe(self) -> None:
        import embedded_browser as eb

        ok, reason = eb.desktop_overlay_available()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(reason, str)
        api = eb.OverlayAPI(False, "no_display")
        self.assertFalse(api.capability()["enabled"])
        # 无窗口 / 未启用时只返回 False，不抛异常、不静默创建窗口
        self.assertFalse(api.status("正在进行"))
        self.assertFalse(api.highlight({"x": 1, "y": 1}))
        self.assertFalse(api.hide())


if __name__ == "__main__":
    unittest.main()
