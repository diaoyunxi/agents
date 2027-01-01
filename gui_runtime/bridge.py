"""运行时与主程序 WS 的桥：共用连接与认证，状态完全隔离。

GUI 事件不进对话事件缓冲、不落会话文件；带 conversation_id 只投递给订阅
该会话的连接。配置开关由主程序在调用前检查。
"""

from __future__ import annotations

import asyncio
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import config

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
        self._offline_events: list[dict] = []   # 无事件循环（离线自检）时留痕，不静默丢
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._contracts = Contracts(self._base_dir / "spec").load()

    def _emit(self, cid: str, event: dict) -> None:
        frame = {**event, "conversation_id": cid}
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        loop = current or self._loop
        if loop is None or loop.is_closed():
            self._offline_events.append(frame)
            return
        coro = self._registry.broadcast(frame, cid)
        if current is loop:
            self._broadcast_tasks.add(loop.create_task(coro))
        else:
            # 适配器在 to_thread 里发事件：线程安全地交回主事件循环
            self._broadcast_tasks.add(asyncio.run_coroutine_threadsafe(coro, loop))
        self._broadcast_tasks = {t for t in self._broadcast_tasks if not t.done()}

    def _runtime(self, cid: str) -> Runtime | None:
        return self._sessions.get(cid)

    def sync(self, cid: str | None = None) -> dict:
        """配置变更后把会话装配对齐到最新服务地址；cid 为空则同步全部会话。"""

        out: dict[str, list[str]] = {}
        targets = ([cid] if cid in self._sessions else []) if cid else list(self._sessions)
        for key in targets:
            try:
                out[key] = self._sessions[key].refresh_services()["changed"]
            except Exception as exc:  # 装配冲突不能静默，交给调用方显示
                self._emit(key, {"event": "gui_event", "kind": "service_error",
                                 "detail": str(exc)})
                out[key] = []
        return {"synced": out}

    def plan(self, cid: str, goal: str = "") -> dict:
        """主干产出动作块；只给前端用于逐个下发，仍须逐个过唯一闸。"""

        rt = self._runtime(cid)
        if not rt:
            return {"ok": False, "reason": "模式未启动"}
        self.sync(cid)
        out = rt.generate_actions(goal)
        return {"ok": True, "actions": out["action_blocks"],
                "degraded": bool(out["degraded"]), "entry": out["entry"],
                "reason": "" if out["action_blocks"] else "主干未产出合法动作块"}

    def test_service(self, slot: str) -> dict:
        """按契约允许的可注入槽探活服务地址；不写任何组件名进核心。"""

        allowed = {s["slot"] for s in self._contracts.service_slots()}
        if slot not in allowed:
            return {"ok": False, "detail": "槽位不支持服务地址注入"}
        raw = config.get("gui_runtime.services." + slot)
        raw = {"base_url": raw} if isinstance(raw, str) else raw
        raw = raw if isinstance(raw, dict) else {}
        base = str(raw.get("base_url") or "").strip().rstrip("/")
        if not base:
            return {"ok": False, "detail": "未填写服务地址"}
        if not (base.startswith("http://") or base.startswith("https://")):
            return {"ok": False, "detail": "地址必须以 http:// 或 https:// 开头"}
        headers = {}
        if str(raw.get("api_key") or ""):
            headers["Authorization"] = "Bearer " + str(raw["api_key"])
        try:
            timeout = max(1.0, min(float(raw.get("timeout") or 5.0), 120.0))
        except (TypeError, ValueError):
            timeout = 5.0
        req = urllib.request.Request(base + "/v1/models", headers=headers)  # noqa: S310 - 已限定协议
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 同上
                status = resp.status
                resp.read(256)
            return {"ok": True, "detail": f"服务可达（HTTP {status}）",
                    "http_status": status, "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
        except urllib.error.HTTPError as exc:
            # 探活端点未实现不代表服务不可达：401/403 是鉴权问题，404/405 只是缺该端点
            return {"ok": exc.code in (401, 403, 404, 405),
                    "detail": f"服务返回 HTTP {exc.code}" +
                              ("（地址可达，但凭据未通过）" if exc.code in (401, 403) else
                               "（地址可达，缺 /v1/models 端点）"),
                    "http_status": exc.code,
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1)}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return {"ok": False, "detail": "连接失败：" + str(exc),
                    "latency_ms": round((time.monotonic() - t0) * 1000, 1)}

    def start(self, cid: str, *, profile: str = "real", goal: str = "") -> dict:
        if cid in self._sessions:
            return {"ok": True, "already": True, **self.status(cid)}
        # 共用主程序的 provider 链路，但不把模型名/参数写进核心运行时；
        # 回调在装配前注入，真机主干适配器构造时即可拿到。
        rt = Runtime(self._contracts, profile=profile, base_dir=self._base_dir,
                     emit=lambda e: self._emit(cid, e),
                     model_stream=lambda payload: self.consume_model_blocks(cid))
        self._sessions[cid] = rt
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
                "slots": rt.slot_report(),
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
                          "timeout": raw.get("timeout") or 20,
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
