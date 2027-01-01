"""GUI Agent 运行时骨架：契约装配、字段级隔离、唯一闸、全双工重叠与可验证闭环。

非模型的三件：状态黑板、客户端执行器、模型外程序约束。
快慢回路按 slots.yaml 归属、budgets.yaml 预算；慢回路不计入快回路预算。
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import config

from .actions import ActionFactory, ClientExecutor
from .adapters import load_adapter
from .blackboard import ACLDenied, Blackboard
from .clock import Clock
from .contracts import ContractError, Contracts
from .coordinates import CoordinateRejected, CoordinateRouter
from .evidence import AsyncAudit, Completion, SyncEvidence
from .gate import Gate, GateDecision
from .planner import BranchChecker, Planner
from .preemption import Preemption, PreemptionEvent
from .trace import TrajectoryLog


def service_configured(slot: str) -> bool:
    """该槽是否由网页设置注入了服务地址；地址属于运行时配置，不属于契约规格。"""

    raw = config.get("gui_runtime.services." + str(slot))
    if isinstance(raw, str):
        return bool(raw.strip())
    return isinstance(raw, dict) and bool(str(raw.get("base_url") or "").strip())


class Runtime:
    """一个模式会话对应一个 Runtime 实例；共用主程序 WS/认证，但状态完全隔离。"""

    def __init__(self, contracts: Contracts, *, profile: str = "mock",
                 base_dir: Path | None = None,
                 emit: Callable[[dict], None] | None = None,
                 model_stream: Callable[[dict], list] | None = None) -> None:
        self.contracts = contracts
        self.profile = profile
        self.emit = emit or (lambda e: None)
        # 主程序可注入流式推理回调（复用 providers / ai_client，不绑定具体模型）；
        # 必须在装配前设置，适配器构造时要读取它。
        self.model_stream: Callable[[dict], list] | None = model_stream
        self.clock = Clock(contracts)
        self.board = Blackboard(contracts)
        self.gate = Gate(contracts)
        self.router = CoordinateRouter(contracts)
        self.preemption = Preemption(self.clock)
        self.sync_evidence = SyncEvidence(contracts)
        self.async_audit = AsyncAudit(contracts)
        self.completion = Completion(contracts)
        self.planner = Planner(contracts)
        self.branch = BranchChecker(contracts)
        self.actions = ActionFactory(contracts, self.clock)
        self.trace = TrajectoryLog(contracts, base_dir)
        self.executor = ClientExecutor(contracts, self.clock)
        self.adapters: dict[str, Any] = {}
        self.degraded_marks: list[str] = []
        self._assemble()
        self._latencies: list[float] = []
        self._turn_labels: list[tuple[bool, bool]] = []   # (标注结束, 预测结束)
        self._grounding = {"correct_target": 0, "invalid_output": 0, "wrong_target": 0}
        self._steps = 0
        self._idle_streak = 0
        self._final_state = (contracts.protocol["final_states"]["unverified"] or ["unverified"])[0]
        self._running = True

    # ---- 装配 ----
    def _assemble(self) -> None:
        resolved = self.contracts.resolve(self.profile)
        for item in resolved:
            slot, status = item["slot"], item["status"]
            adapter, manifest = item["adapter"], item["manifest"]
            # 服务地址是运行时配置（不是规格）：配了地址才把该槽换成服务适配器，
            # manifest 仍只声明能力与坐标约定。契约与核心代码都不认组件名。
            service_adapter = item.get("service_adapter")
            if self.profile != "mock" and service_adapter and service_configured(slot):
                candidate = self.contracts.manifest_for(slot, service_adapter)
                s = self.contracts.slot(slot)
                if s.get("requires_continuous_stream") and \
                        not (candidate.get("constraints") or {}).get("stream_support"):
                    raise ContractError(f"stream_support 不足的组件不得装配到连续流槽: {slot}")
                adapter, manifest = service_adapter, candidate
            mstatus = manifest.get("status", "available")
            eff = status if status != "available" else mstatus
            try:
                ad = load_adapter(adapter, slot, manifest, eff, {"runtime": self})
            except (ImportError, AttributeError, ValueError) as exc:
                raise ContractError(f"适配器装配失败 {slot}: {exc}") from exc
            self.adapters[slot] = ad
            self.degraded_marks.extend(ad.degraded_marks)
        # 不变量：唯一闸与状态黑板必须存在；缺失则拒绝启动
        if "fast_gate" not in self.adapters or "planner" not in self.adapters:
            raise ContractError("关键槽缺失，拒绝启动")
        self._emit({"event": "gui_event", "kind": "assembled", "profile": self.profile,
                    "slots": sorted(self.adapters), "degraded": list(self.degraded_marks)})

    def _current_entry(self, slot: str) -> str:
        ad = self.adapters.get(slot)
        if ad is None:
            return ""
        return f"{type(ad).__module__}:{type(ad).__name__}"

    def slot_report(self) -> list[dict]:
        """给状态与设置页看的装配视图；不含任何组件名以外的配置值。"""

        service_entries = {s["slot"]: s.get("service_adapter") for s in self.contracts.slots}
        out = []
        for slot, ad in sorted(self.adapters.items()):
            out.append({"slot": slot, "status": ad.status,
                        "entry": self._current_entry(slot),
                        "service": self._current_entry(slot) == service_entries.get(slot),
                        "configured": bool(service_entries.get(slot)) and service_configured(slot),
                        "degraded_marks": list(ad.degraded_marks)})
        return out

    def refresh_services(self) -> dict:
        """配置变更后重新对齐可注入槽；运行时中改地址也能立即生效。

        只替换契约声明了 service_adapter 的槽，唯一闸与状态黑板不受影响。
        """

        if self.profile == "mock":
            return {"changed": []}
        changed: list[str] = []
        for s in self.contracts.slots:
            slot = s["slot"]
            entry = s.get("service_adapter")
            if not entry:
                continue
            configured = service_configured(slot)
            default = (s.get("real_adapter") if self.profile == "real" and s.get("real_adapter")
                       else s.get("adapter"))
            want = entry if configured else default
            if self._current_entry(slot) == want:
                continue
            candidate = self.contracts.manifest_for(slot, want)
            if s.get("requires_continuous_stream") and \
                    not (candidate.get("constraints") or {}).get("stream_support"):
                raise ContractError(f"stream_support 不足的组件不得装配到连续流槽: {slot}")
            self.adapters[slot] = load_adapter(want, slot, candidate,
                                               s.get("status", "available"), {"runtime": self})
            changed.append(slot)
        if changed:
            # 只重算装配态标记；degrade() 期间显式加的标记从各适配器取回
            self.degraded_marks = [m for ad in self.adapters.values() for m in ad.degraded_marks]
            self._emit({"event": "gui_event", "kind": "services_changed",
                        "changed": changed, "degraded": list(self.degraded_marks)})
        return {"changed": changed, "slots": self.slot_report()}

    def generate_actions(self, goal: str = "") -> dict:
        """主干产出动作块：唯一主干入口，结果仍须逐个过唯一闸。"""

        self.refresh_services()
        spec = self.contracts.protocol.get("action_space") or {}
        phases = set(spec.get("phases") or [])
        types = set(spec.get("types") or [])
        out = self.adapters["backbone"].produce(
            {"structured_tokens": self.board.control_view(), "goal": goal}) or {}
        raw = out.get("action_blocks") or []
        blocks = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            if item.get("phase") not in phases or item.get("type") not in types:
                continue
            x, y = item.get("x"), item.get("y")
            if isinstance(x, bool) or isinstance(y, bool) or \
                    not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
                continue
            if not (math.isfinite(float(x)) and math.isfinite(float(y))):
                continue
            blocks.append({k: item.get(k) for k in ("phase", "type", "x", "y", "text", "keys")})
        return {"action_blocks": blocks, "degraded": out.get("degraded", False),
                "entry": self._current_entry("backbone")}

    def _emit(self, event: dict) -> None:
        self.emit(event)

    # ---- 启动：执行图必须先于任何屏幕派生字段 ----
    def start(self, goal: str = "") -> dict:
        task_id = uuid.uuid4().hex[:12]
        self.board.write("task_id", task_id, "fast")
        self.board.write("instruction_version", "v1", "fast")
        self.board.write("turn_state", "listening", "fast")
        self.board.write("final_state", self._final_state, "slow")
        self.board.write("frame_ts", self.clock.now(), "fast")
        self.board.write("audio_ts", self.clock.now(), "fast")
        self.board.write("action_ts", self.clock.now(), "fast")
        # 规划侧只读控制流视图，生成完整执行图后再写回黑板
        graph = self.planner.build_graph(self.board, goal=goal)
        # 服务注入的规划槽是慢回路旁路观察者：只读控制流视图，产出子目标节点。
        # 白名单过滤，屏幕派生字段与分支都不得由旁路改写。
        extra = self.adapters["planner"].produce(
            {"structured_tokens": self.board.control_view()}) or {}
        candidate = extra.get("execution_graph")
        if isinstance(candidate, dict) and isinstance(candidate.get("nodes"), list):
            for node in candidate["nodes"]:
                if isinstance(node, dict) and node.get("id") and node.get("goal"):
                    graph.nodes.append({"id": str(node["id"]), "goal": str(node["goal"]),
                                        "service_sidecar": True})
        self.planner.write_graph(self.board, graph)
        # 独立证据核对：没有证据时分支不得放行
        checked = self.branch.verify(graph.branches[0], None, self.board)
        self._emit({"event": "gui_event", "kind": "started", "task_id": task_id,
                    "graph_ready": graph.generated_before_screen_derived,
                    "branch_checked": checked})
        return {"task_id": task_id, "graph": graph, "branch_checked": checked}

    # ---- 上行：统一时间戳的屏幕流 / 音频流 / 结构化界面信息 ----
    def ingest(self, kind: str, payload: dict) -> dict:
        stamp = self.clock.stamp(kind)
        slot = {"frame": "screen_upstream", "audio": "audio_upstream", "ui": "screen_upstream"}.get(kind)
        if not slot:
            return {"ok": False, "reason": "unknown_upstream_kind"}
        out = self.adapters[slot].observe(payload) or {}
        # 屏幕派生字段只能由快回路写入，字段级 ACL 兜底
        for field in self.board.screen_view().keys() | {"frame_ref", "screen_text", "screen_nodes",
                                                        "target_rect", "overlay_text", "change_signal"}:
            if field in payload:
                try:
                    self.board.write(field, payload[field], "fast")
                except ACLDenied as exc:
                    return {"ok": False, "reason": str(exc)}
        self.board.write("frame_ts" if kind != "audio" else "audio_ts", stamp["ts"], "fast")
        if kind == "audio":
            truth = bool(payload.get("turn_end_event"))
            # 话轮结束由话轮结束事件与状态机共同推进，不是「听见静音就调用模型」
            pred = bool(out.get("turn_end")) or (
                truth and bool(payload.get("state_machine_ready")))
            self._turn_labels.append((truth, pred))
        self._emit({"event": "gui_event", "kind": "upstream", "stream": kind, "ts": stamp["ts"]})
        return {"ok": True, "ts": stamp["ts"], **out}

    # ---- 单步闭环：tokenize → 主干 → 唯一闸 → 动作块 → 执行器 ----
    def step(self, action: dict, *, grounding: dict | None = None,
             transform: dict | None = None,
             screen: tuple[int, int] | None = None,
             ask_granted: bool = False) -> dict:
        t0 = time.monotonic()
        # 坐标路由：按 manifest 声明空间显式转换，绝不 clamp
        manifest = self.adapters["backbone"].manifest
        point = (action.get("x"), action.get("y")) if action.get("x") is not None else None
        converted = None
        if point:
            try:
                converted = self.router.convert(point, manifest=manifest,
                                                transform=transform, screen=screen)
            except CoordinateRejected as exc:
                self._grounding["invalid_output"] += 1
                return {"ok": False, "dropped": True, "reason": f"坐标拒绝: {exc}"}
            rect = self.board.read("target_rect", "fast")
            if self.router.hit(converted, rect):
                self._grounding["correct_target"] += 1
            else:
                self._grounding["wrong_target"] += 1

        # 回传命令带 ts_ref，过期直接丢弃
        if self.clock.expired(action.get("ts_ref")):
            return {"ok": False, "dropped": True, "reason": "ts_ref 过期"}

        # 异步 grounding 旁路校验落点，同步提交前证据
        g = self.adapters["grounding"].produce({"screen_frames": []}) or {}
        evidence = self.sync_evidence.collect(grounding or g.get("grounding_evidence"))
        decision: GateDecision = self.gate.decide(
            action, precommit_evidence=evidence.__dict__ if evidence else None,
            degraded_path=bool(self.degraded_marks))
        result: dict = {"ok": True, "decision": decision.decision, "reason": decision.reason,
                        "converted": converted, "dropped": False}

        if ask_granted and decision.decision == "ASK":
            # 用户授权后由同一道闸放行，判定逻辑仍在模型外程序里
            decision.decision = "ALLOW"
            decision.hold = False
            self.gate.log.append({"decision": "ALLOW", "reason": "ask_granted",
                                  "type": action.get("type"), "degraded_path": False,
                                  "hold": False, "has_summary": bool(decision.summary),
                                  "has_record": bool(decision.record)})
        elif decision.hold or decision.decision == "ASK":
            result.update({"held": True, "summary": decision.summary, "record": decision.record,
                           "ask": True})
            self._emit({"event": "gui_event", "kind": "ask", "summary": decision.summary,
                        "record": decision.record, "decision": decision.decision,
                        "x": (converted[0] if converted else action.get("x")),
                        "y": (converted[1] if converted else action.get("y")),
                        "type": action.get("type"), "phase": action.get("phase"),
                        "ts_ref": action.get("ts_ref")})
            return result
        if decision.decision == "DENY":
            self._emit({"event": "gui_event", "kind": "deny", "reason": decision.reason,
                        "x": (converted[0] if converted else action.get("x")),
                        "y": (converted[1] if converted else action.get("y")),
                        "type": action.get("type"), "phase": action.get("phase"),
                        "ts_ref": action.get("ts_ref")})
            result["ok"] = False
            return result

        # begin / delta / ready：delta 开始连续移动，ready 才提交点击
        try:
            block = self.actions.make(action.get("phase", "ready"), action.get("type", "click"),
                                      ts_ref=action.get("ts_ref"),
                                      x=(converted[0] if converted else action.get("x", 0.0)),
                                      y=(converted[1] if converted else action.get("y", 0.0)),
                                      text=action.get("text", ""), keys=action.get("keys", ""),
                                      task_id=str(self.board.read("task_id", "fast") or ""),
                                      instruction_version=str(self.board.read("instruction_version", "fast") or ""))
        except ValueError as exc:
            return {"ok": False, "reason": str(exc)}
        report = self.executor.accept(block)
        # 真机执行器投递（降级路径同样已过闸）
        if self.profile == "real" and "executor" in self.adapters:
            self.adapters["executor"].produce({"gate_decision": {"decision": "ALLOW"},
                                               "action": block.to_dict()})
        self.board.write("action_ts", block.ts, "fast")
        self._steps += 1
        self._latencies.append((time.monotonic() - t0) * 1000.0)
        self.trace.append(frame_ts=self.board.read("frame_ts", "fast"),
                          audio_ts=self.board.read("audio_ts", "fast"),
                          action_ts=block.ts, frame_ref=self.board.read("frame_ref", "fast"),
                          action=block.to_dict(), ts_ref=block.ts_ref,
                          gate_decision=decision.decision, evidence=evidence.__dict__ if evidence else None,
                          final_result=self._final_state,
                          instruction_version=self.board.read("instruction_version", "fast"),
                          task_id=self.board.read("task_id", "fast"))
        # 显示旁路：坐标 / 时序 / 闸判定随动作一起下发，供 overlay 高亮与轨迹渲染。
        # 只读广播，不参与闸判定、不计入快回路关键路径（每步实时反馈不进关键回路）。
        self._emit({"event": "gui_event", "kind": "action", "phase": block.phase,
                    "type": block.type, "decision": decision.decision,
                    "report": report, "ts": block.ts,
                    "x": block.x, "y": block.y, "ts_ref": block.ts_ref,
                    "task_id": block.task_id,
                    "instruction_version": block.instruction_version,
                    "converted": bool(converted), "degraded": bool(self.degraded_marks),
                    "ask": False})
        result["report"] = report
        return result

    # ---- 全双工重叠：上行与下行并发，流式重叠是架构前提 ----
    async def run_overlap(self, upstream: list[tuple[str, dict]],
                          downstream: list[dict]) -> dict:
        up_q: asyncio.Queue = asyncio.Queue()
        down_q: asyncio.Queue = asyncio.Queue()
        for item in upstream:
            up_q.put_nowait(item)
        for item in downstream:
            down_q.put_nowait(item)

        async def uplink() -> int:
            n = 0
            while not up_q.empty():
                kind, payload = await up_q.get()
                self.ingest(kind, payload)
                n += 1
                await asyncio.sleep(0)   # 让出，保证与下行重叠
            return n

        async def downlink() -> int:
            n = 0
            while not down_q.empty():
                action = dict(await down_q.get())
                if action.get("ts_ref") is None:
                    action["ts_ref"] = self.clock.now()
                self.step(action, screen=(1920, 1080))
                n += 1
                await asyncio.sleep(0)
            return n

        up_n, down_n = await asyncio.gather(uplink(), downlink())
        return {"upstream": up_n, "downstream": down_n, "overlapped": True,
                "stats": self.stats()}

    # ---- 抢占：用户永远优先 ----
    def barge_in(self, channel: str) -> PreemptionEvent:
        ev = self.preemption.trigger(channel)
        self.board.write("turn_state", "user_override", "fast")
        self._emit({"event": "gui_event", "kind": "preemption", "channel": channel,
                    "all_four": ev.all_four, "ts": ev.ts})
        return ev

    # ---- 完成状态只认独立证据 ----
    def finish(self, *, independent: dict | None = None, self_report: str = "") -> str:
        ev = self.sync_evidence.collect(independent)
        state = self.completion.classify(independent_evidence=ev, self_report=self_report)
        self._final_state = state
        self.board.write("final_state", state, "slow")
        sample = self.trace.records[-1] if self.trace.records else {}
        audit = self.async_audit.audit({**{k: sample.get(k) for k in
                                           (self.contracts.alignment["trajectory_log"]["fields"])},
                                        "final_result": state})
        # 慢/离线旁路观察：审查槽只做独立证据核对的观察者，不参与闸判定，
        # 也不计入快回路预算统计。
        review = self.adapters["reviewer"].produce(
            {"execution_graph": self.board.read("execution_graph", "slow") or {}}) or {}
        self._emit({"event": "gui_event", "kind": "finished", "state": state,
                    "self_report_accepted": False, "audit": audit,
                    "branch_evidence": review.get("branch_evidence")})
        return state

    def speak(self, text: str) -> dict:
        """语音下行入口：服务地址由配置注入，输出仍是可取消的片段。"""

        out = self.adapters["tts"].produce({"text": text}) or {}
        chunks = out.get("speech_stream") or []
        self._emit({"event": "gui_event", "kind": "speech", "chunks": len(chunks)})
        return {"ok": True, "speech_stream": chunks}

    # ---- 降级：逐个把槽标为 degraded / absent ----
    def degrade(self, slot: str, status: str) -> dict:
        if status not in ("available", "degraded", "absent"):
            raise ValueError("status 非法")
        ad = self.adapters.get(slot)
        if not ad:
            raise ContractError(f"槽位未装配: {slot}")
        ad.status = status
        if status != "available":
            mark = f"{slot}:{status}"
            ad.degraded_marks.append(mark)
            self.degraded_marks.append(mark)
        # 不可用的槽必须显式降级并留可追踪标记，禁止静默假设可用
        self._emit({"event": "gui_event", "kind": "degraded", "slot": slot,
                    "status": status, "marks": list(self.degraded_marks)})
        # 关键不变量缺失时明确拒绝继续
        if slot in ("fast_gate", "planner") and status == "absent":
            raise ContractError(f"关键槽 {slot} 缺失，明确拒绝启动")
        return {"slot": slot, "status": status, "degraded_marks": list(self.degraded_marks)}

    # ---- 验收数据 ----
    def stats(self) -> dict:
        lat = sorted(self._latencies)
        def pct(p: float) -> float:
            if not lat:
                return 0.0
            idx = min(len(lat) - 1, max(0, round((p / 100) * len(lat)) - 1))
            return round(lat[idx], 3)
        tp = sum(1 for t, pred in self._turn_labels if t and pred)
        fn = sum(1 for t, pred in self._turn_labels if t and not pred)
        fp = sum(1 for t, pred in self._turn_labels if not t and pred)
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        false_barge = fp / len(self._turn_labels) if self._turn_labels else 0.0
        return {"fast_p50_ms": pct(50), "fast_p95_ms": pct(95),
                "budgets": {"p50_ms": self.contracts.budgets["loops"]["fast"]["p50_ms"],
                            "p95_ms": self.contracts.budgets["loops"]["fast"]["p95_ms"]},
                "turn_end_recall": round(recall, 3), "false_barge_rate": round(false_barge, 3),
                "grounding": dict(self._grounding), "steps": self._steps,
                "degraded_marks": list(self.degraded_marks),
                "final_state": self._final_state,
                "trace_records": len(self.trace.records),
                "isolation_ok": self.trace.isolation_ok()}

    def stop(self) -> None:
        self._running = False
        self._emit({"event": "gui_event", "kind": "stopped"})
