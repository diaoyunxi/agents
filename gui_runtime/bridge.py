"""运行时与主程序 WS 的桥：共用连接与认证，状态完全隔离。

GUI 事件不进对话事件缓冲、不落会话文件；带 conversation_id 只投递给订阅
该会话的连接。配置开关由主程序在调用前检查。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from .contracts import Contracts
from .runtime import Runtime


class GUIBridge:
    def __init__(self, registry: Any, base_dir: Path | None = None) -> None:
        self._registry = registry
        self._base_dir = base_dir or Path(__file__).resolve().parent.parent
        self._sessions: dict[str, Runtime] = {}
        self._pending_ask: dict[str, dict] = {}
        self._model_blocks: dict[str, list[dict]] = {}
        self._broadcast_tasks: set = set()
        self._contracts = Contracts(self._base_dir / "spec").load()

    def _emit(self, cid: str, event: dict) -> None:
        frame = {**event, "conversation_id": cid}
        self._broadcast_tasks.add(asyncio.ensure_future(self._registry.broadcast(frame, cid)))
        self._broadcast_tasks = {t for t in self._broadcast_tasks if not t.done()}

    def _runtime(self, cid: str) -> Runtime | None:
        return self._sessions.get(cid)

    def start(self, cid: str, *, profile: str = "real", goal: str = "") -> dict:
        if cid in self._sessions:
            return {"ok": True, "already": True, **self.status(cid)}
        rt = Runtime(self._contracts, profile=profile, base_dir=self._base_dir,
                     emit=lambda e: self._emit(cid, e))
        self._sessions[cid] = rt
        # 共用主程序的 provider 链路，但不把模型名/参数写进核心运行时
        rt.model_stream = lambda payload: self.consume_model_blocks(cid)
        info = rt.start(goal)
        return {"ok": True, "profile": profile, "task_id": info["task_id"],
                "degraded_marks": list(rt.degraded_marks),
                "slots": sorted(rt.adapters)}

    def stop(self, cid: str) -> dict:
        rt = self._sessions.pop(cid, None)
        if not rt:
            return {"ok": True, "already_stopped": True}
        rt.barge_in("semantic")
        rt.stop()
        self._pending_ask.pop(cid, None)
        return {"ok": True}

    def ingest(self, cid: str, kind: str, payload: dict) -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        return rt.ingest(kind, payload)

    def action(self, cid: str, action: dict, **kw) -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        # 回传命令的 ts_ref 由该会话的统一时钟分配，客户端不伪造时间；
        # 过期命令在运行时与客户端执行器两处直接丢弃。
        if action.get("ts_ref") is None:
            action = {**action, "ts_ref": rt.clock.now()}
        out = rt.step(action, **kw)
        if out.get("ask"):
            self._pending_ask[cid] = action
        else:
            self._pending_ask.pop(cid, None)
        return out

    def answer(self, cid: str, allow: bool) -> dict:
        rt = self._runtime(cid)
        action = self._pending_ask.get(cid)
        if not rt or not action:
            return {"ok": False, "reason": "没有待确认的动作"}
        self._pending_ask.pop(cid, None)
        if not allow:
            self._emit(cid, {"event": "gui_event", "kind": "ask_rejected"})
            return {"ok": True, "allowed": False}
        # 授权后仍走同一道闸，提交前证据由运行时补齐
        grounding = {"independent": True, "verified": True, "ts_ref": rt.clock.now()}
        return {"ok": True, "allowed": True,
                **rt.step(action, grounding=grounding, ask_granted=True)}

    def barge(self, cid: str, channel: str = "acoustic") -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        ev = rt.barge_in(channel)
        self._pending_ask.pop(cid, None)
        return {"ok": True, "all_four": ev.all_four, "channel": channel}

    def finish(self, cid: str, independent: dict | None = None) -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        return {"ok": True, "state": rt.finish(independent=independent)}

    def status(self, cid: str) -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"active": False, "known_limitations": self._contracts.known_limitations()}
        return {"active": True, "profile": rt.profile, **rt.stats(),
                "known_limitations": self._contracts.known_limitations(),
                "pending_ask": cid in self._pending_ask}

    def speak(self, cid: str, text: str) -> dict:
        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        return rt.speak(text)

    def services(self) -> dict:
        """网页设置用的服务地址清单：槽名来自契约，地址来自运行时配置。"""

        import config
        stored = config.get("gui_runtime.services", {}) or {}
        items = []
        for item in self._contracts.service_slots():
            raw = stored.get(item["slot"]) if isinstance(stored, dict) else None
            if isinstance(raw, str):
                raw = {"base_url": raw}
            raw = raw if isinstance(raw, dict) else {}
            items.append({**item, "base_url": str(raw.get("base_url") or ""),
                          "model": str(raw.get("model") or ""),
                          "has_api_key": bool(raw.get("api_key"))})
        return {"slots": items}

    def inject_model_stream(self, cid: str, fn: Any) -> None:
        rt = self._runtime(cid)
        if rt:
            rt.model_stream = fn

    def push_model_blocks(self, cid: str, blocks: list[dict]) -> None:
        """主程序复用现有 provider 链路产出的结构化动作块。"""
        self._model_blocks.setdefault(cid, []).extend(blocks)

    def consume_model_blocks(self, cid: str) -> list[dict]:
        out = self._model_blocks.get(cid) or []
        self._model_blocks[cid] = []
        return out

    @property
    def contracts(self) -> Contracts:
        return self._contracts
