"""WebSocket 服务端：连接管理、操作分发、对话任务管理、事件广播与重连回放。

所有前端请求都通过 /ws 发送，后端不再暴露 REST 端点（仅保留页面路由与一次性认证）。
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import WebSocket, WebSocketDisconnect

from chat_persistence import ChatCollector, clear_pending, pending_path

import ai_client
import config
import conversation_store
import git_update
import mcp_manager
import prompt_builder
import skill_loader
import skill_selector
from common import ChangeCollector, read_text, relative, resolve_path
from tools import loader as tool_loader
from gui_runtime.bridge import GUIBridge

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #

BUFFER_SIZE = 200          # 每会话事件缓冲长度（重连回放）
PING_INTERVAL = 30.0      # 心跳间隔（秒）
BASE_DIR = Path(__file__).resolve().parent


# --------------------------------------------------------------------------- #
# 连接注册表
# --------------------------------------------------------------------------- #


class ConnectionRegistry:
    """管理所有活跃的 WebSocket 连接，支持按会话广播与定点发送。"""

    def __init__(self) -> None:
        self._conns: dict[str, Connection] = {}  # conn_id -> Connection
        self._lock = asyncio.Lock()

    async def add(self, conn: "Connection") -> None:
        async with self._lock:
            self._conns[conn.conn_id] = conn

    async def remove(self, conn: "Connection") -> None:
        async with self._lock:
            self._conns.pop(conn.conn_id, None)

    @property
    def count(self) -> int:
        return len(self._conns)

    @staticmethod
    def _visible(conn: "Connection", conversation_id: str) -> bool:
        """会话事件只发给订阅了该会话的连接；全局事件（conversation_id 为空）发给所有连接。"""
        if not conn.authenticated:
            return False
        return not conversation_id or conversation_id in getattr(conn, "subscriptions", ())

    async def broadcast(self, event: dict, conversation_id: str = "") -> None:
        """广播事件；带会话标识的事件只发给订阅该会话的已认证连接。"""
        frame = json.dumps(event, ensure_ascii=False)
        async with self._lock:
            conns = list(self._conns.values())
        for conn in conns:
            if not self._visible(conn, conversation_id):
                continue
            try:
                await conn.send_raw(frame)
            except Exception:  # noqa: BLE001
                pass

    async def _send_to_conversation(self, conversation_id: str, frame: str) -> None:
        """向订阅该会话的已认证连接发送会话相关事件。"""
        async with self._lock:
            conns = list(self._conns.values())
        for conn in conns:
            if not self._visible(conn, conversation_id):
                continue
            try:
                await conn.send_raw(frame)
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- #
# 对话任务管理器
# --------------------------------------------------------------------------- #


class ChatTaskManager:
    """管理对话任务：每个会话由一个独立 agent 子进程执行。

    主进程不再运行 agent 循环。supervisor 把 worker 的事件/结束帧交给
    :meth:`on_worker_frame`；本类负责加 seq、入缓冲、广播，并 fan-out 给内部
    消费者（会话落盘）与 SSE 订阅者。子进程崩溃重拉时事件流不中断，同一队列
    继续接收续跑事件，直到 worker 发 finished 才落盘结束。
    """

    def __init__(self, registry: ConnectionRegistry, supervisor=None) -> None:
        self._registry = registry
        self._supervisor = supervisor
        self._tasks: dict[str, asyncio.Task] = {}       # conversation_id -> Task
        self._buffers: dict[str, deque] = {}            # conversation_id -> 事件缓冲
        self._seqs: dict[str, int] = {}                  # conversation_id -> seq
        self._running: dict[str, dict] = {}              # conversation_id -> 状态
        self._queues: dict[str, list[asyncio.Queue]] = {}   # cid -> 订阅队列
        self._lock = asyncio.Lock()

    def set_supervisor(self, supervisor) -> None:
        self._supervisor = supervisor

    @property
    def supervisor(self):
        return self._supervisor

    # ---- 任务生命周期 ----

    async def start(self, conversation_id: str, message: str, history: list,
                    provider_id: str = "", model: str = "", workspace: str = "",
                    skills: list | None = None, mode: str = "",
                    persist: bool = True, queue: asyncio.Queue | None = None) -> str:
        """为该会话拉起/复用 agent 子进程并派发一轮对话，返回 session_id。

        ``persist=False`` 供遗留 SSE 端点使用：不创建会话文件、不落盘消息，
        避免每次 /api/chat 请求都污染会话列表。``queue`` 允许调用方预先订阅，
        保证不会错过 start 之后的第一批事件。
        """
        async with self._lock:
            if conversation_id in self._tasks:
                raise ValueError(f"对话 {conversation_id} 已有任务在运行")
            self._buffers[conversation_id] = deque(maxlen=BUFFER_SIZE)
            self._seqs[conversation_id] = 0

        session_id = uuid.uuid4().hex[:12]
        stream_queue = queue if queue is not None else asyncio.Queue()
        async with self._lock:
            self._queues[conversation_id] = [stream_queue]

        if self._supervisor is None:
            raise RuntimeError("agent 子进程监督器未初始化")

        # 会话文件仍只由主进程写，避免多进程竞争
        if persist:
            checkpoint = pending_path(BASE_DIR, conversation_id)
            leftover = ChatCollector.restore(checkpoint)
            clear_pending(checkpoint)
            if not conversation_store.get(conversation_id):
                conversation_store.create(
                    cid=conversation_id, title=message[:24] or "新对话", workspace=workspace)
            if leftover is not None:
                # 上次主进程在生成中途意外退出：前端已看到的文本先补写，再接新消息
                conversation_store.append_message(
                    conversation_id, leftover.build_message("interrupted"),
                    title=message[:24] or "新对话")
            conversation_store.append_message(
                conversation_id, {"role": "user", "content": message})
            await self._emit(conversation_id, {
                "event": "chat.start", "conversation_id": conversation_id,
                "session_id": session_id, "ts": int(time.time()),
            })

        payload = {
            "message": message, "history": history,
            "provider_id": provider_id, "model": model,
            "workspace": workspace, "skills": skills, "mode": mode,
        }
        ok = await self._supervisor.run(conversation_id, payload, session_id)
        if not ok:
            async with self._lock:
                self._queues.pop(conversation_id, None)
                self._buffers.pop(conversation_id, None)
                self._seqs.pop(conversation_id, None)
            raise RuntimeError("agent 子进程启动失败，请查看 worker_logs/ 下的日志")

        task = asyncio.create_task(
            self._run(conversation_id, session_id, message, stream_queue, persist))
        async with self._lock:
            self._tasks[conversation_id] = task
            self._running[conversation_id] = {
                "session_id": session_id, "started_at": time.time(), "status": "running",
            }
        return session_id

    async def stop(self, conversation_id: str) -> bool:
        """中止对话任务：取消主进程消费者，并通知子进程停止当前轮。"""
        async with self._lock:
            task = self._tasks.get(conversation_id)
            if task is None or task.done():
                return False
            info = self._running.get(conversation_id, {})
            info["status"] = "stopping"
        task.cancel()
        if self._supervisor is not None:
            await self._supervisor.stop(conversation_id)
        return True

    def is_running(self, conversation_id: str) -> bool:
        task = self._tasks.get(conversation_id)
        return task is not None and not task.done()

    def running_states(self) -> dict:
        """返回所有运行中/停止中任务的摘要（供重连回放）。"""
        out = {}
        for cid, info in self._running.items():
            task = self._tasks.get(cid)
            if task is not None and not task.done():
                out[cid] = info
        return out

    # ---- 事件桥接 ----

    async def _emit(self, conversation_id: str, event: dict) -> None:
        """事件入缓冲并广播（附 seq，保证顺序）。"""
        buf = self._buffers.get(conversation_id)
        if buf is None:
            return
        seq = self._seqs.get(conversation_id, 0)
        self._seqs[conversation_id] = seq + 1
        event = dict(event)
        event["seq"] = seq
        buf.append(event)
        await self._registry.broadcast(event, conversation_id)

    async def on_worker_frame(self, conversation_id: str, kind: str,
                              payload: dict) -> None:
        """supervisor 回调：广播事件并分发给所有订阅队列。"""
        if kind == "event":
            payload = dict(payload)
            payload.setdefault("conversation_id", conversation_id)
            payload.setdefault("ts", int(time.time()))
            await self._emit(conversation_id, payload)
        # kind == "flush"：崩溃重拉前由 supervisor 发出，交给 _run 立即落盘
        async with self._lock:
            queues = list(self._queues.get(conversation_id, []))
        for q in queues:
            q.put_nowait((kind, payload))

    def subscribe(self, conversation_id: str) -> asyncio.Queue:
        """供遗留 SSE 端点镜像事件流。"""
        q: asyncio.Queue = asyncio.Queue()
        self._queues.setdefault(conversation_id, []).append(q)
        return q

    def unsubscribe(self, conversation_id: str, q: asyncio.Queue) -> None:
        queues = self._queues.get(conversation_id)
        if queues and q in queues:
            queues.remove(q)

    # ---- 会话落盘消费者 ----

    async def _run(self, conversation_id: str, session_id: str, message: str,
                   queue: asyncio.Queue, persist: bool = True) -> None:
        """消费 worker 事件流，收集并写入会话文件；崩溃续跑期间不结束。"""
        collector = ChatCollector()
        checkpoint = pending_path(BASE_DIR, conversation_id)

        def _flush(reason: str = "") -> None:
            """落盘当前段落并清空收集器；flush 后事件另起一段，避免续跑重复累加。"""
            if persist and collector.has_content():
                conversation_store.append_message(
                    conversation_id, collector.build_message(reason),
                    title=message[:24] or "新对话")
            collector.reset()
            clear_pending(checkpoint)

        async def _local(event: dict) -> None:
            """主进程自己生成的事件：广播给前端的同时也送进收集器。

            否则 `_run` 里直接 `_emit` 的 error 文本只会出现在前端，
            不会写进会话文件（又一处「只传前端」的漏写）。
            """
            collector.collect(event)
            await self._emit(conversation_id, event)
            if persist:
                collector.persist(checkpoint)

        try:
            while True:
                kind, payload = await queue.get()
                if kind == "flush":
                    # 子进程崩溃重拉前：先把已推给前端的内容落盘。断点轮会被
                    # 重新请求，这里清空收集器可避免文件里出现两份相同文本。
                    _flush("crashed")
                    continue
                if kind == "finished":
                    reason = str(payload.get("reason") or "completed")
                    if reason == "worker_crashed":
                        # 连续崩溃已达上限、不再重拉；把最后的错误提示也落盘
                        await _local({
                            "event": "chat.stopped", "conversation_id": conversation_id,
                            "session_id": session_id, "reason": "worker_crashed",
                            "ts": int(time.time()),
                        })
                        await _local({
                            "event": "end", "conversation_id": conversation_id,
                            "session_id": session_id, "reason": "worker_crashed",
                            "ts": int(time.time()),
                        })
                        _flush("abandoned")
                    else:
                        if reason not in ("completed", "cancelled"):
                            await _local({
                                "event": "error", "conversation_id": conversation_id,
                                "session_id": session_id,
                                "message": "agent 子进程结束: " + reason,
                                "ts": int(time.time()),
                            })
                            await _local({
                                "event": "end", "conversation_id": conversation_id,
                                "session_id": session_id, "reason": reason,
                                "ts": int(time.time()),
                            })
                        _flush("cancelled" if reason == "cancelled" else "")
                    break
                if kind != "event":
                    continue
                event = dict(payload)
                event.setdefault("conversation_id", conversation_id)
                event.setdefault("ts", int(time.time()))
                # 广播已由 on_worker_frame 完成，这里只做元数据补齐与收集。
                # delta（流式分片）也必须进收集器：只有 message.raw 的话，
                # 流式到一半被停止/崩溃时前端已显示的文本会丢。
                collector.collect(event)
                if persist:
                    # 原子写检查点，主进程意外退出后下次同会话新消息可补写。
                    collector.persist(checkpoint)

        except asyncio.CancelledError:
            async with self._lock:
                info = self._running.get(conversation_id, {})
                info["status"] = "cancelled"
            await _local({
                "event": "chat.stopped", "conversation_id": conversation_id,
                "session_id": session_id, "reason": "cancelled",
                "ts": int(time.time()),
            })
            _flush("cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            await _local({
                "event": "error", "conversation_id": conversation_id,
                "session_id": session_id, "message": str(exc), "ts": int(time.time()),
            })
            await _local({
                "event": "end", "conversation_id": conversation_id,
                "session_id": session_id, "reason": "error", "ts": int(time.time()),
            })
            _flush("error")
        finally:
            clear_pending(checkpoint)
            async with self._lock:
                self._tasks.pop(conversation_id, None)
                info = self._running.get(conversation_id, {})
                if info.get("status") != "cancelled":
                    info["status"] = "finished"
                self._queues.pop(conversation_id, None)
                self._buffers.pop(conversation_id, None)
                self._seqs.pop(conversation_id, None)

    def buffered_events(self, conversation_id: str) -> list[dict]:
        buf = self._buffers.get(conversation_id)
        return list(buf) if buf else []

    async def pending_questions(self) -> list[dict]:
        """挂起提问由各 worker 上报；主进程不再持有 interaction._PENDING。"""
        if self._supervisor is None:
            return []
        return await self._supervisor.pending_questions()


# --------------------------------------------------------------------------- #
# 操作分发器
# --------------------------------------------------------------------------- #


def _seed_fallback_models(cfg: dict) -> None:
    """首次拿到模型列表时，自动把全部文本模型填入故障切换列表（不改动总列表）。"""
    for provider in cfg.get("providers", []) or []:
        if provider.get("fallback_initialized") or provider.get("fallback_models"):
            continue
        if not provider.get("models"):
            continue
        provider["fallback_models"] = ai_client.text_model_ids(
            provider.get("models") or [], provider)
        provider["fallback_initialized"] = True


def _needs_fallback_seed(cfg: dict) -> bool:
    return any(
        p.get("models") and not p.get("fallback_initialized") and not p.get("fallback_models")
        for p in (cfg.get("providers", []) or [])
    )


def gui_enabled() -> bool:
    """实时桌面模式的功能开关（默认关闭），由配置体系提供。"""
    return bool(config.get("gui_runtime.enabled", False))


class OperationDispatcher:
    """处理前端通过 WS 发来的操作帧。"""

    def __init__(self, registry: ConnectionRegistry, task_manager: ChatTaskManager) -> None:
        self._registry = registry
        self._tm = task_manager

    async def dispatch(self, conn: "Connection", op: str, data: dict,
                       msg_id: str) -> None:
        """分发操作，结果通过 ack / error 帧返回。"""
        handler = self._HANDLERS.get(op)
        if handler is None:
            await self._reply(conn, msg_id, "error", detail=f"未知操作: {op}")
            return
        try:
            # 非对象的 data 会在这里变成结构化错误，而不是让 .get() 抛异常
            # 冒泡到 handle_connection 关闭整条 WebSocket。
            if not isinstance(data, dict):
                raise ValueError("data 必须是对象")
            result = handler(conn, data)
            # 兼容同步与异步 handler
            if asyncio.iscoroutine(result):
                result = await result
            await self._reply(conn, msg_id, "ack", data=result)
            # 仅在请求被接受后才更新订阅，并在切换会话时清掉旧会话，
            # 避免失败请求留下订阅、或订阅集合随连接生命周期无限增长。
            if op in ("chat.send", "chat.attach") and hasattr(conn, "subscriptions"):
                cid = str((result or {}).get("conversation_id") or "").strip() if isinstance(result, dict) else ""
                if cid:
                    conn.subscriptions.clear()
                    conn.subscriptions.add(cid)
        except ValueError as exc:
            await self._reply(conn, msg_id, "error", detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            await self._reply(conn, msg_id, "error", detail=f"内部错误: {exc}")

    async def _reply(self, conn: "Connection", msg_id: str, op: str,
                     data: Any = None, detail: str = "") -> None:
        frame: dict = {"op": op, "msg_id": msg_id}
        if data is not None:
            frame["data"] = data
        if detail:
            frame["detail"] = detail
        await conn.send_json(frame)

    # ---- 各操作实现 ----

    def _auth(self, conn: "Connection", data: dict) -> dict:
        token = str(data.get("token", ""))
        # 复用 app 模块的会话校验（通过回调注入，避免循环导入）
        if conn._auth_checker and not conn._auth_checker(token):
            raise ValueError("认证失败：令牌无效或已过期")
        conn.authenticated = True
        return {"token": "ok"}

    def _auth_logout(self, conn: "Connection", data: dict) -> dict:
        if conn._logout_handler:
            conn._logout_handler()
        return {}

    def _auth_password(self, conn: "Connection", data: dict) -> dict:
        old = str(data.get("old_password", ""))
        new = str(data.get("new_password", ""))
        if not new or len(new) < 4:
            raise ValueError("新密码至少 4 位")
        current = config.get("auth.password", "")
        if old != current:
            raise ValueError("原密码不正确")

        def _mutate(cfg):
            cfg["auth"]["password"] = new
            cfg["auth"]["setup_done"] = True

        config.update(_mutate)
        return {}

    def _auth_sudo(self, conn: "Connection", data: dict) -> dict:
        password = str(data.get("password", ""))
        current = config.get("sudo", {}) or {}
        if password:
            if not current.get("enabled") and not current.get("ciphertext"):
                raise ValueError("sudo 密码尚未启用，请先在设置中启用并填写初始密码")
            encoded = config.encrypt_sudo_password(password)

            def _mutate(cfg):
                cfg.setdefault("sudo", {}).update(encoded)
                cfg["sudo"]["enabled"] = bool(data.get("enabled", True))

            config.update(_mutate)
        else:
            enabled = bool(data.get("enabled", False))
            if enabled and not current.get("ciphertext"):
                raise ValueError("sudo 密码尚未设置，无法启用")

            def _mutate(cfg):
                cfg.setdefault("sudo", {})["enabled"] = enabled

            config.update(_mutate)
        return {"sudo": config.public_config()["sudo"]}

    def _sudo_verify(self, conn: "Connection", data: dict) -> dict:
        password = str(data.get("password", ""))
        ok = config.verify_sudo_password(password, config.get("sudo", {}) or {})
        return {"ok": ok}

    def _config_get(self, conn: "Connection", data: dict) -> dict:
        return config.public_config()

    async def _config_put(self, conn: "Connection", data: dict) -> dict:
        allowed_top = {"ai", "tool_limits", "tool_toggles", "mcp_servers", "server", "ui", "custom", "compression", "gui_runtime"}
        payload = data or {}

        # 服务地址是运行时配置：键必须来自契约声明的可注入槽，避免把规格写回代码。
        gui_patch = payload.get("gui_runtime")
        if isinstance(gui_patch, dict) and "services" in gui_patch:
            from gui_runtime.contracts import Contracts
            allowed_slots = {s["slot"] for s in Contracts(BASE_DIR / "spec").load().service_slots()}
            cleaned = config.normalize_gui_services(gui_patch["services"], allowed_slots)
            payload = dict(payload, gui_runtime=dict(gui_patch, services=cleaned))

        server_patch = payload.get("server")
        if isinstance(server_patch, dict) and "workspace" in server_patch:
            raw = str(server_patch.get("workspace") or ".").strip() or "."
            try:
                target = config.resolve_workspace(raw)
            except config.WorkspaceError as exc:
                raise ValueError(str(exc))
            if not target.is_dir():
                raise ValueError(f"工作区目录不存在：{target}")
            server_patch["workspace"] = raw

        # providers / mcp_servers 是数组，前端按「全量替换」提交；
        # 旧逻辑只接受 dict 顶层键，导致 MCP 服务器保存请求被静默丢弃。
        list_top = {"providers", "mcp_servers"}
        for key in list_top:
            if key not in payload:
                continue
            error = config.validate_list_update(key, payload[key])
            if error:
                raise ValueError(error)

        def _mutate(cfg):
            for key, value in payload.items():
                if key in list_top:
                    config.apply_list_update(cfg, key, value)
                elif key in allowed_top and isinstance(value, dict):
                    if key in ("tool_toggles", "custom"):
                        cfg[key] = value
                    else:
                        cfg.setdefault(key, {}).update(value)

        config.update(_mutate)
        # 服务地址/装配档位改动立即对齐到已启动的实时桌面会话
        bridge = get_gui_bridge()
        if bridge is not None:
            bridge.sync()
        if "mcp_servers" in payload:
            await mcp_manager.reconcile(payload["mcp_servers"])
        # 广播配置变更
        asyncio.ensure_future(self._registry.broadcast({"op": "config.changed", "ts": int(time.time())}))
        return {"config": config.public_config()}

    def _config_reload(self, conn: "Connection", data: dict) -> dict:
        config.load(force=True)
        return {"config": config.public_config()}

    def _providers_list(self, conn: "Connection", data: dict) -> dict:
        if _needs_fallback_seed(config.load()):
            config.update(_seed_fallback_models)
        items = config.public_config().get("providers", [])
        return {"providers": items, "active": config.get("ai.active_provider_id", ""),
                "model": config.get("ai.active_model", "")}

    def _providers_add(self, conn: "Connection", data: dict) -> dict:
        name = str(data.get("name", "")).strip()
        base_url = str(data.get("base_url", "")).strip()
        if not name or not base_url:
            raise ValueError("名称与 Base URL 必填")
        provider = {
            "id": data.get("id") or "prov_" + secrets.token_hex(4),
            "name": name,
            "type": data.get("type") or "openai",
            "base_url": base_url,
            "api_key": str(data.get("api_key", "")),
            "models": [],
            "default_model": data.get("default_model", ""),
            "headers": data.get("headers") or {},
        }

        def _mutate(cfg):
            existing = next((p for p in cfg["providers"] if p.get("id") == provider["id"]), None)
            if existing:
                if not provider["api_key"]:
                    provider["api_key"] = existing.get("api_key", "")
                existing.update(provider)
            else:
                cfg["providers"].append(provider)
            if not cfg["ai"].get("active_provider_id"):
                cfg["ai"]["active_provider_id"] = provider["id"]

        config.update(_mutate)
        return {"provider": provider}

    def _providers_delete(self, conn: "Connection", data: dict) -> dict:
        pid = str(data.get("pid", ""))
        found = next((p for p in config.get("providers", []) if p.get("id") == pid), None)
        if not found:
            raise ValueError("提供商不存在")

        def _mutate(cfg):
            cfg["providers"] = [p for p in cfg["providers"] if p.get("id") != pid]
            if cfg["ai"].get("active_provider_id") == pid:
                cfg["ai"]["active_provider_id"] = cfg["providers"][0]["id"] if cfg["providers"] else ""

        config.update(_mutate)
        return {}

    async def _providers_models(self, conn: "Connection", data: dict) -> dict:
        pid = str(data.get("pid", ""))
        provider = dict(self._find_provider(pid))
        for key in ("base_url", "api_key", "name"):
            if data.get(key):
                provider[key] = data[key]
        provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))
        try:
            models = await ai_client.fetch_models(provider)
        except Exception as exc:
            raise ValueError(str(exc))

        def _mutate(cfg):
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    item["base_url"] = provider["base_url"]
                    if data.get("api_key"):
                        item["api_key"] = provider["api_key"]
                    item["models"] = models
                    item["models_updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    # 自动填充的列表随新模型列表同步；用户手动编辑过的列表保持不变
                    if not item.get("fallback_custom"):
                        item["fallback_models"] = ai_client.text_model_ids(models, item)
                        item["fallback_initialized"] = True

        config.update(_mutate)
        return {"models": models, "count": len(models)}

    async def _providers_test(self, conn: "Connection", data: dict) -> dict:
        pid = str(data.get("pid", ""))
        provider = dict(self._find_provider(pid))
        for key in ("base_url", "api_key"):
            if data.get(key):
                provider[key] = data[key]
        provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))
        model = str(data.get("model", "") or "").strip()
        if model:
            mtype = data.get("model_type") or ai_client.model_type_of(provider, model)
            try:
                res = await ai_client.test_model_by_type(provider, model, mtype)
            except Exception as exc:
                raise ValueError(str(exc))
            return {"ok": res.get("ok", False), "model": model, "model_type": res.get("type"),
                    "detail": res.get("detail"), "elapsed_ms": res.get("elapsed_ms")}
        try:
            return await ai_client.test_provider(provider)
        except Exception as exc:
            raise ValueError(str(exc))

    async def _providers_invoke(self, conn: "Connection", data: dict) -> dict:
        import base64
        pid = str(data.get("pid", ""))
        provider = dict(self._find_provider(pid))
        model = str(data.get("model", "") or "").strip()
        if not model:
            raise ValueError("model 必填")
        mtype = data.get("type") or ai_client.model_type_of(provider, model)
        if mtype not in ai_client.MODEL_TYPES:
            raise ValueError(f"type 必须是 {'/'.join(ai_client.MODEL_TYPES)}")
        call_payload = {k: v for k, v in data.items() if k not in ("pid", "model", "type")}
        try:
            out = await ai_client.model_inference(provider, model, mtype, call_payload)
        except Exception as exc:
            raise ValueError(str(exc))
        result = out.get("result")
        if out["type"] == "text_to_speech" and isinstance(result, dict):
            ab = result.get("audio_bytes")
            if ab is not None:
                result["audio_b64"] = base64.b64encode(ab).decode("ascii")
                result.pop("audio_bytes", None)
        return {"ok": True, "model": model, "type": out["type"], "result": result}

    def _providers_select(self, conn: "Connection", data: dict) -> dict:
        pid = str(data.get("pid", ""))
        self._find_provider(pid)
        model = str(data.get("model", "")).strip()
        if not model:
            raise ValueError("请选择模型")

        def _mutate(cfg):
            cfg["ai"]["active_provider_id"] = pid
            cfg["ai"]["active_model"] = model
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    item["default_model"] = model

        config.update(_mutate)
        return {"model": model}

    def _providers_model_type(self, conn: "Connection", data: dict) -> dict:
        pid = str(data.get("pid", ""))
        self._find_provider(pid)
        model = str(data.get("model", "")).strip()
        mtype = str(data.get("type", "")).strip()
        if not model:
            raise ValueError("model 必填")
        if mtype and mtype not in ai_client.MODEL_TYPES:
            raise ValueError(f"type 必须是 {'/'.join(ai_client.MODEL_TYPES)}")

        def _mutate(cfg):
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    overrides = item.setdefault("model_type_overrides", {})
                    if mtype:
                        overrides[model] = mtype
                    else:
                        overrides.pop(model, None)

        config.update(_mutate)
        return {"model": model, "type": mtype or ai_client.detect_model_type(model)}

    async def _providers_classify_models(self, conn: "Connection", data: dict) -> dict:
        """把模型名交给 AI 判定类型，结果写入本地缓存并刷新模型列表显示。"""
        pid = str(data.get("pid", ""))
        provider = self._find_provider(pid)
        incoming = data.get("models")
        if not isinstance(incoming, list):
            incoming = provider.get("models") or []
        ids = [str(m.get("id") if isinstance(m, dict) else m or "").strip() for m in incoming]
        ids = [mid for mid in ids if mid]
        if not ids:
            raise ValueError("请先获取模型列表")
        try:
            classified = await ai_client.classify_model_types(
                provider, ids, cache_model=str(data.get("cache_model") or "").strip(),
                force=bool(data.get("force")))
        except Exception as exc:  # noqa: BLE001
            raise ValueError(str(exc)) from exc

        def _mutate(cfg):
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    overrides = item.get("model_type_overrides") or {}
                    for m in item.get("models") or []:
                        mid = m.get("id")
                        if mid in classified and mid not in overrides:
                            m["type"] = classified[mid]
                    if classified and not item.get("fallback_custom"):
                        item["fallback_models"] = ai_client.text_model_ids(
                            item.get("models") or [], item)
                        item["fallback_initialized"] = True

        config.update(_mutate)
        provider2 = self._find_provider(pid)
        return {"classified": classified, "count": len(classified),
                "models": provider2.get("models", [])}

    def _providers_fallback_models(self, conn: "Connection", data: dict) -> dict:
        """保存故障切换列表（只改 fallback_models，不触碰模型总列表与默认模型）。"""
        pid = str(data.get("pid", ""))
        provider = self._find_provider(pid)
        if data.get("refill"):
            ordered = ai_client.text_model_ids(provider.get("models") or [], provider)
        else:
            incoming = data.get("models")
            if not isinstance(incoming, list):
                raise ValueError("models 必须是数组")
            ordered = []
            for item in incoming:
                mid = str(item if isinstance(item, str) else
                          (item.get("id") if isinstance(item, dict) else "") or "").strip()
                if mid and mid not in ordered:
                    ordered.append(mid)

        def _mutate(cfg):
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    item["fallback_models"] = ordered
                    item["fallback_initialized"] = True
                    # 手动增删/排序后不再被自动填充覆盖；「重新填充」恢复自动同步
                    item["fallback_custom"] = not bool(data.get("refill"))

        config.update(_mutate)
        return {"models": ordered}

    def _models_get(self, conn: "Connection", data: dict) -> dict:
        pid = data.get("provider_id") or config.get("ai.active_provider_id", "")
        providers = config.get("providers", []) or []
        provider = next((p for p in providers if p.get("id") == pid), None)
        return {
            "provider_id": pid,
            "model": config.get("ai.active_model", ""),
            "models": (provider or {}).get("models", []),
        }

    def _tools_list(self, conn: "Connection", data: dict) -> dict:
        return {"tools": tool_loader.list_tools(), "limits": config.get("tool_limits", {})}

    def _tools_refresh(self, conn: "Connection", data: dict) -> dict:
        tool_loader.refresh()
        return {"tools": tool_loader.list_tools()}

    def _tools_toggle(self, conn: "Connection", data: dict) -> dict:
        name = str(data.get("name", "")).strip()
        if not name:
            raise ValueError("工具名不能为空")
        enabled = data.get("enabled", True)

        def _mutate(cfg):
            cfg.setdefault("tool_toggles", {})[name] = bool(enabled)

        config.update(_mutate)
        return {"name": name, "enabled": bool(enabled)}

    def _tools_custom_config(self, conn: "Connection", data: dict) -> dict:
        custom = data.get("custom")
        if not isinstance(custom, dict):
            raise ValueError("data 必须包含 'custom' 字段（对象）")

        def _mutate(cfg):
            cfg["custom"] = custom

        config.update(_mutate)
        return {"custom": custom}

    def _tools_doc(self, conn: "Connection", data: dict) -> dict:
        name = str(data.get("name", "")).strip()
        item = tool_loader.get_tool(name)
        if not item:
            raise ValueError("工具不存在")
        return {"name": name, "doc": item["doc"]}

    def _skills_list(self, conn: "Connection", data: dict) -> dict:
        items = skill_loader.load_skills()
        if data.get("slim"):
            items = [{"name": s["name"], "description": s["description"],
                      "when_to_use": s["when_to_use"]} for s in items]
        return {"skills": items}

    async def _skill_select(self, conn: "Connection", data: dict) -> dict:
        text = data.get("text", "")
        provider_id = data.get("provider_id", "")
        model = data.get("model", "")
        result = await skill_selector.select_skills(text.strip() or "(空)", provider_id, model)
        return result

    def _prompts_list(self, conn: "Connection", data: dict) -> dict:
        return {"prompts": config.public_config().get("custom_prompts", [])}

    _PROMPT_NAME_MAX = 80
    _PROMPT_CONTENT_MAX = 20000
    _PROMPT_COUNT_MAX = 50

    def _prompt_values(self, data: dict, current: dict | None = None) -> dict:
        if current is not None and not any(key in data for key in ("name", "content", "enabled")):
            raise ValueError("没有可更新的 Prompt 字段")
        values = dict(current or {})
        for key in ("name", "content"):
            if key in data:
                if not isinstance(data[key], str):
                    raise ValueError(f"{key} 必须是字符串")
                values[key] = data[key].strip()
            elif current is None:
                values[key] = ""
        if "enabled" in data:
            if type(data["enabled"]) is not bool:
                raise ValueError("enabled 必须是布尔值")
            values["enabled"] = data["enabled"]
        elif current is None or "enabled" not in values:
            values["enabled"] = True
        name = values.get("name", "")
        content = values.get("content", "")
        if not name:
            raise ValueError("Prompt 名称不能为空")
        if "\n" in name or "\r" in name:
            raise ValueError("Prompt 名称不能包含换行符")
        if len(name) > self._PROMPT_NAME_MAX:
            raise ValueError(f"Prompt 名称不能超过 {self._PROMPT_NAME_MAX} 个字符")
        if not content:
            raise ValueError("Prompt 内容不能为空")
        if len(content) > self._PROMPT_CONTENT_MAX:
            raise ValueError(f"Prompt 内容不能超过 {self._PROMPT_CONTENT_MAX} 个字符")
        return {"name": name, "content": content, "enabled": values["enabled"]}

    def _prompt_list(self, cfg: dict) -> list:
        items = cfg.get("custom_prompts")
        if not isinstance(items, list):
            items = []
            cfg["custom_prompts"] = items
        return items

    def _assert_prompt_name(self, items: list, name: str, exclude_id: str = "") -> None:
        normalized = name.casefold()
        for item in items:
            if isinstance(item, dict) and item.get("id") != exclude_id \
                    and str(item.get("name", "")).strip().casefold() == normalized:
                raise ValueError("已存在同名 Prompt，请使用其它名称")

    def _prompts_add(self, conn: "Connection", data: dict) -> dict:
        values = self._prompt_values(data)
        item = {"id": "prompt_" + secrets.token_hex(6), **values}

        def _mutate(cfg):
            items = self._prompt_list(cfg)
            if len(items) >= self._PROMPT_COUNT_MAX:
                raise ValueError(f"最多可保存 {self._PROMPT_COUNT_MAX} 个自定义 Prompt")
            self._assert_prompt_name(items, item["name"])
            items.append(item)

        config.update(_mutate)
        return {"prompt": item}

    def _prompts_update(self, conn: "Connection", data: dict) -> dict:
        prompt_id = str(data.get("id", ""))
        current = next((item for item in config.get("custom_prompts", []) or []
                        if isinstance(item, dict) and item.get("id") == prompt_id), None)
        if current is None:
            raise ValueError("Prompt 不存在")
        values = self._prompt_values(data, current)
        item = {"id": prompt_id, **values}

        def _mutate(cfg):
            items = self._prompt_list(cfg)
            existing = next((e for e in items if isinstance(e, dict) and e.get("id") == prompt_id), None)
            if existing is None:
                raise ValueError("Prompt 不存在")
            self._assert_prompt_name(items, item["name"], exclude_id=prompt_id)
            existing.clear()
            existing.update(item)

        config.update(_mutate)
        return {"prompt": item}

    def _prompts_delete(self, conn: "Connection", data: dict) -> dict:
        prompt_id = str(data.get("id", ""))

        def _mutate(cfg):
            items = self._prompt_list(cfg)
            index = next((idx for idx, item in enumerate(items)
                          if isinstance(item, dict) and item.get("id") == prompt_id), None)
            if index is None:
                raise ValueError("Prompt 不存在")
            items.pop(index)

        config.update(_mutate)
        return {"id": prompt_id}

    # ---- 密钥栏（值加密存放，公开视图只回键名与是否设置） ----

    _VAULT_KEY_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
    _VAULT_KEY_MAX = 64
    _VAULT_VALUE_MAX = 4096
    _VAULT_COUNT_MAX = 50

    def _vault_public(self, item: dict) -> dict:
        return {"id": item.get("id"), "key": item.get("key"),
                "enabled": item.get("enabled", True) is not False,
                "has_value": bool(item.get("ciphertext"))}

    def _vault_list(self, cfg: dict) -> list:
        items = cfg.get("vault")
        if not isinstance(items, list):
            items = []
            cfg["vault"] = items
        return items

    def _vault_values(self, data: dict, current: dict | None = None) -> dict:
        if current is not None and not any(k in data for k in ("key", "value", "enabled")):
            raise ValueError("没有可更新的密钥字段")
        values = dict(current or {})
        key = values.get("key", "")
        if "key" in data:
            key = str(data["key"] or "").strip()
        if not key:
            raise ValueError("键名不能为空")
        if len(key) > self._VAULT_KEY_MAX:
            raise ValueError(f"键名不能超过 {self._VAULT_KEY_MAX} 个字符")
        if not self._VAULT_KEY_RE.match(key):
            raise ValueError("键名只能用字母、数字、下划线、点、连字符，且以字母/数字/下划线开头")
        values["key"] = key
        if "enabled" in data:
            if type(data["enabled"]) is not bool:
                raise ValueError("enabled 必须是布尔值")
            values["enabled"] = data["enabled"]
        elif "enabled" not in values:
            values["enabled"] = True
        raw = data.get("value")
        if raw is not None and not isinstance(raw, str):
            raise ValueError("value 必须是字符串")
        if isinstance(raw, str) and raw.strip():
            if len(raw) > self._VAULT_VALUE_MAX:
                raise ValueError(f"密钥值不能超过 {self._VAULT_VALUE_MAX} 个字符")
            values.update(config.encrypt_secret(raw))
        elif current is None:
            raise ValueError("密钥值不能为空")
        # 留空的 value 表示不修改已存密文（列表不回显明文）；id 由调用方设置
        return {"key": key, "enabled": values["enabled"],
                **{k: values[k] for k in ("enc_key", "iv", "ciphertext") if k in values}}

    def _assert_vault_key(self, items: list, key: str, exclude_id: str = "") -> None:
        normalized = key.casefold()
        for item in items:
            if (isinstance(item, dict) and item.get("id") != exclude_id
                    and str(item.get("key", "")).strip().casefold() == normalized):
                raise ValueError("已存在同名密钥键，请使用其它键名")

    def _vault_list_op(self, conn: Connection, data: dict) -> dict:
        return {"vault": config.public_config().get("vault", [])}

    def _vault_add(self, conn: Connection, data: dict) -> dict:
        values = self._vault_values(data)
        item = {"id": "vault_" + secrets.token_hex(6), **values}

        def _mutate(cfg):
            items = self._vault_list(cfg)
            if len(items) >= self._VAULT_COUNT_MAX:
                raise ValueError(f"最多可保存 {self._VAULT_COUNT_MAX} 个密钥")
            self._assert_vault_key(items, item["key"])
            items.append(item)

        config.update(_mutate)
        return {"vault": self._vault_public(item)}

    def _vault_update(self, conn: Connection, data: dict) -> dict:
        vault_id = str(data.get("id", ""))
        current = next((item for item in config.get("vault", []) or []
                        if isinstance(item, dict) and item.get("id") == vault_id), None)
        if current is None:
            raise ValueError("密钥不存在")
        values = self._vault_values(data, current)
        item = {"id": vault_id, **values}

        def _mutate(cfg):
            items = self._vault_list(cfg)
            existing = next((e for e in items if isinstance(e, dict) and e.get("id") == vault_id), None)
            if existing is None:
                raise ValueError("密钥不存在")
            self._assert_vault_key(items, item["key"], exclude_id=vault_id)
            existing.clear()
            existing.update(item)

        config.update(_mutate)
        return {"vault": self._vault_public(item)}

    def _vault_delete(self, conn: Connection, data: dict) -> dict:
        vault_id = str(data.get("id", ""))

        def _mutate(cfg):
            items = self._vault_list(cfg)
            index = next((idx for idx, item in enumerate(items)
                          if isinstance(item, dict) and item.get("id") == vault_id), None)
            if index is None:
                raise ValueError("密钥不存在")
            items.pop(index)

        config.update(_mutate)
        return {"id": vault_id}

    async def _prompt_get(self, conn: "Connection", data: dict) -> dict:
        await mcp_manager.refresh_prompt()
        text = prompt_builder.build_system_prompt()
        return {"prompt": text, "chars": len(text), "tools": len(tool_loader.registry())}

    async def _mcp_list(self, conn: "Connection", data: dict) -> dict:
        servers = config.public_config().get("mcp_servers", [])
        return {"servers": servers, "status": await mcp_manager.status()}

    async def _mcp_refresh(self, conn: "Connection", data: dict) -> dict:
        await mcp_manager.close_all()
        text = await mcp_manager.refresh_prompt()
        return {"prompt_chars": len(text), "status": await mcp_manager.status()}

    async def _mcp_tools(self, conn: "Connection", data: dict) -> dict:
        return {"tools": await mcp_manager.list_all_tools()}

    def _files_list(self, conn: "Connection", data: dict) -> dict:
        path = data.get("path", "") or "."
        root = config.workspace_dir()
        target = resolve_path(path)
        if not target.exists():
            raise ValueError("路径不存在")
        items = []
        if target.is_dir():
            for entry in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
                items.append({"name": entry.name, "path": relative(entry), "dir": entry.is_dir(),
                              "size": entry.stat().st_size if entry.is_file() else 0})
        return {"root": str(root), "path": relative(target) or ".", "items": items}

    def _workspaces_list(self, conn: "Connection", data: dict) -> dict:
        """列出某目录下的子文件夹，供前端工作区选择窗口使用。

        path 缺省 / 空为默认工作区；".." 表示上一级目录；其它为绝对或 ~ 路径。
        """
        raw = str(data.get("path", "") or "").strip()
        target = config.workspace_dir() if not raw else config.resolve_workspace(raw)
        if not target.is_dir():
            raise ValueError(f"目录不存在：{target}")
        items = []
        try:
            for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
                if entry.is_dir() and not entry.name.startswith('.'):
                    items.append({"name": entry.name, "path": str(entry)})
        except OSError:
            pass
        result = {"default": str(config.workspace_dir()), "path": str(target),
                  "items": items}
        parent = target.parent
        if parent != target:
            result["parent"] = {"name": parent.name or str(parent), "path": str(parent)}
        return result

    def _workspace_default(self, conn: "Connection", data: dict) -> dict:
        """把某个目录设为默认工作区（与设置页保存 server.workspace 同语义）。"""
        raw = str(data.get("path", "") or "").strip()
        if not raw:
            raise ValueError("路径不能为空")
        target = config.resolve_workspace(raw)
        if not target.is_dir():
            raise ValueError(f"目录不存在：{target}")
        config.update(lambda cfg: cfg.setdefault("server", {}).update(workspace=str(target)))
        return {"workspace": str(target)}

    def _file_read(self, conn: "Connection", data: dict) -> dict:
        path = data.get("path", "")
        target = resolve_path(path, must_exist=True)
        if target.is_dir():
            raise ValueError("这是目录")
        return {"path": relative(target), "content": read_text(target, limit=200000)}

    # ---- 对话操作 ----

    async def _chat_send(self, conn: "Connection", data: dict) -> dict:
        message = str(data.get("message", "")).strip()
        if not message:
            raise ValueError("消息不能为空")
        conversation_id = str(data.get("conversation_id", "") or "")
        history = data.get("history") or []
        provider_id = str(data.get("provider_id", "") or "")
        model = str(data.get("model", "") or "")
        workspace = str(data.get("workspace", "") or "").strip()

        # 极简模式：提示词 ≤15 字，只暴露终端执行工具，每轮最多 1 次调用，不加载技能
        mode = "minimal" if str(data.get("mode", "") or "").strip().lower() == "minimal" else ""

        raw_skills = data.get("skills")
        if raw_skills is None:
            skills_param = None
        elif isinstance(raw_skills, str):
            skills_param = [raw_skills] if raw_skills.strip() else []
        elif isinstance(raw_skills, list):
            skills_param = [str(s).strip() for s in raw_skills if str(s).strip()]
        else:
            skills_param = None

        if workspace:
            try:
                ws_path = config.resolve_workspace(workspace)
            except config.WorkspaceError as exc:
                raise ValueError(str(exc))
            if not ws_path.is_dir():
                raise ValueError(f"工作区目录不存在：{ws_path}")

        # 自动新建的对话要把工作区写进元数据，_run 才能据此隔离任务上下文
        if not conversation_id:
            conversation_id = conversation_store.create(
                title=message[:24] or "新对话", workspace=workspace)["id"]
        # 订阅必须早于 tm.start()：start 会立即广播 chat.start 事件。
        # 切换会话时先清掉旧订阅，启动失败则回滚，不留无效会话 ID。
        if hasattr(conn, "subscriptions"):
            conn.subscriptions.clear()
            conn.subscriptions.add(conversation_id)

        # 历史消息由后端提供（从 conversation 加载），不再依赖前端传入
        conv = conversation_store.get(conversation_id)
        if conv:
            # _run 会把当前 user 消息写入会话存储；此处传给运行时的是已有历史，
            # 当前 user_input 由 agent_runtime.build_messages_from_history 追加。
            history = conv.get("messages", [])

        try:
            session_id = await self._tm.start(
                conversation_id, message, history,
                provider_id, model, workspace, skills_param, mode,
            )
        except Exception:
            if hasattr(conn, "subscriptions"):
                conn.subscriptions.discard(conversation_id)
            raise
        return {"session_id": session_id, "conversation_id": conversation_id}

    async def _chat_stop(self, conn: "Connection", data: dict) -> dict:
        conversation_id = str(data.get("conversation_id", ""))
        ok = await self._tm.stop(conversation_id)
        return {"stopped": ok}

    async def _chat_attach(self, conn: "Connection", data: dict) -> dict:
        """附加到运行中的任务：回放缓冲事件 + 挂起问题 + 运行状态。

        用于 CLI/WebUI 重新进入后接管正在执行的对话。连接从未断开（重新打开
        页面/CLI）时收不到 resync 回放，attach 是此时唯一的回放入口；断开重连
        场景下也可与 resync 互补。缓冲在任务结束时清理，已完成对话的历史由
        conversation_store 返回。
        """
        conversation_id = str(data.get("conversation_id", ""))
        if not conversation_id:
            raise ValueError("conversation_id 必填")
        running = self._tm.running_states()
        events = self._tm.buffered_events(conversation_id)
        events.sort(key=lambda e: e.get("seq") or 0)
        still_running = self._tm.is_running(conversation_id) or conversation_id in running

        # 挂起问题由各 worker 上报并自带 conversation_id，主进程只做汇总。
        pending = await self._tm.pending_questions()

        return {
            "conversation_id": conversation_id,
            "running": still_running,
            "events": events,
            "running_tasks": running,
            "pending_questions": pending,
            "conversation": conversation_store.get(conversation_id),
        }

    async def _question_answer(self, conn: "Connection", data: dict) -> dict:
        qid = str(data.get("qid", ""))
        sup = self._tm.supervisor
        pending = await sup.pending_questions() if sup is not None else []
        item = next((q for q in pending if str(q.get("id") or "") == qid), None)
        if item is None:
            raise ValueError("问题不存在或已过期")
        if item.get("answered"):
            raise ValueError("该问题已回答")
        answer = data.get("answer")
        if item.get("multi_select"):
            if isinstance(answer, str):
                answer = [answer] if answer.strip() else []
            if not isinstance(answer, list) or not answer:
                raise ValueError("该问题为多选，answer 需为非空数组")
            answer = [str(a) for a in answer]
        else:
            if isinstance(answer, list):
                answer = answer[0] if len(answer) == 1 else None
            answer = str(answer or "").strip()
            if not answer:
                raise ValueError("answer 不能为空")
        if sup is None or not await sup.answer(qid, answer):
            raise ValueError("该问题已回答或已关闭")
        # 广播问题已回答
        asyncio.ensure_future(self._registry.broadcast({
            "op": "question.answered", "qid": qid, "answer": answer, "ts": int(time.time())
        }, conversation_id=str(item.get("conversation_id") or "")))
        return {"answer": answer}

    def _conversations_list(self, conn: "Connection", data: dict) -> dict:
        running = self._tm.running_states()
        return {
            "conversations": conversation_store.list_conversations(),
            "running": running,
        }

    def _conversations_get(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("cid", ""))
        conv = conversation_store.get(cid)
        if conv is None:
            raise ValueError("对话不存在")
        return {"conversation": conv}

    def _conversations_create(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("id") or "")
        title = str(data.get("title", "新对话"))
        workspace = str(data.get("workspace", "") or "")
        conv = conversation_store.create(cid=cid, title=title, workspace=workspace)
        return {"conversation": conv}

    def _conversations_update(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("cid", ""))
        conv = conversation_store.get(cid)
        if conv is None:
            raise ValueError("对话不存在")
        if "title" in data:
            conv["title"] = data["title"]
        if "workspace" in data:
            conv["workspace"] = str(data.get("workspace") or "").strip()
        if "messages" in data:
            conv["messages"] = data["messages"]
        conv = conversation_store.save(conv)
        return {"conversation": conv}

    def _conversations_delete(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("cid", ""))
        conversation_store.delete(cid)
        return {}

    # ---- 实时桌面模式（共用 WS/认证，状态与对话链路隔离） ----
    def _gui_bridge(self) -> "GUIBridge":
        if not gui_enabled():
            raise ValueError("实时桌面模式未启用，请先在设置中开启")
        bridge = get_gui_bridge()
        if bridge is None:
            raise ValueError("运行时桥未就绪")
        return bridge

    def _gui_start(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("conversation_id") or "")
        if not cid:
            raise ValueError("缺少 conversation_id")
        # 带会话标识的事件与高频上行帧只投递给订阅者；开模式即订阅
        conn.subscriptions.add(cid)
        return self._gui_bridge().start(cid, profile=str(data.get("profile") or "real"),
                                       goal=str(data.get("goal") or ""))

    def _gui_stop(self, conn: "Connection", data: dict) -> dict:
        return self._gui_bridge().stop(str(data.get("conversation_id") or ""))

    def _gui_services(self, conn: "Connection", data: dict) -> dict:
        """设置页读取服务地址清单；槽名与装配入口由契约给出。"""

        bridge = get_gui_bridge()
        if bridge is None:
            return {"slots": []}
        return bridge.services()

    def _gui_speak(self, conn: "Connection", data: dict) -> dict:
        return self._gui_bridge().speak(str(data.get("conversation_id") or ""),
                                        str(data.get("text") or ""))

    def _gui_status(self, conn: "Connection", data: dict) -> dict:
        bid = str(data.get("conversation_id") or "")
        bridge = get_gui_bridge()
        if bridge is None:
            return {"active": False}
        return bridge.status(bid)

    def _gui_action(self, conn: "Connection", data: dict) -> dict:
        cid = str(data.get("conversation_id") or "")
        action = data.get("action")
        if not cid or not isinstance(action, dict):
            raise ValueError("缺少 conversation_id 或 action")
        return self._gui_bridge().action(cid, action)

    def _gui_answer(self, conn: "Connection", data: dict) -> dict:
        return self._gui_bridge().answer(str(data.get("conversation_id") or ""),
                                         bool(data.get("allow")))

    def _gui_barge(self, conn: "Connection", data: dict) -> dict:
        return self._gui_bridge().barge(str(data.get("conversation_id") or ""),
                                        str(data.get("channel") or "acoustic"))

    def _gui_finish(self, conn: "Connection", data: dict) -> dict:
        ind = data.get("independent")
        return self._gui_bridge().finish(str(data.get("conversation_id") or ""),
                                        ind if isinstance(ind, dict) else None)

    async def _provider_blocks(self, bridge, cid: str, goal: str) -> tuple[list[dict], str]:
        """主程序 provider 兜底：未配置主干服务地址时仍可产出动作块。"""

        import re
        provider, model = ai_client._resolve_active_provider_model()
        if not provider or not model:
            return [], "未配置可用的 AI 提供商或主干服务地址"
        phases = bridge.contracts.protocol["action_space"]["phases"]
        types = bridge.contracts.protocol["action_space"]["types"]
        instruction = ("只输出 JSON 对象，形如 {\"action_blocks\":[...]}；"
                       "每个动作含 phase/type/x/y/text/keys，取值必须来自给定集合："
                       f"phase={phases}，type={types}。不要输出其它文字。")
        messages = [{"role": "system", "content": instruction},
                    {"role": "user", "content": goal[:4000]}]
        try:
            text, _thinking, _calls = await ai_client.chat(provider, model, messages,
                                                           max_tokens_override=512)
        except Exception as exc:  # noqa: BLE001 - 服务不可用要给出可读原因
            return [], "AI 提供商调用失败：" + str(exc)
        blocks: list[dict] = []
        try:
            m = re.search(r"\{[\s\S]*\}", text or "")
            parsed = json.loads(m.group(0)) if m else {}
            raw = parsed.get("action_blocks") or []
            blocks = [b for b in raw if isinstance(b, dict)
                      and b.get("phase") in phases and b.get("type") in types]
        except (ValueError, TypeError, AttributeError):
            blocks = []
        bridge.push_model_blocks(cid, blocks)
        return blocks, "" if blocks else "AI 提供商未返回合法动作块"

    async def _gui_plan(self, conn: "Connection", data: dict) -> dict:
        """主干产出真实动作块：优先已注入的服务主干，否则 provider 兜底。"""

        bridge = self._gui_bridge()
        cid = str(data.get("conversation_id") or "")
        if not cid:
            raise ValueError("缺少 conversation_id")
        goal = str(data.get("goal") or data.get("text") or "")
        bridge.sync(cid)
        slots = (bridge.status(cid).get("slots") or [])
        backbone = next((x for x in slots if x.get("slot") == "backbone"), {})
        service_backbone = bool(backbone.get("service") and backbone.get("configured"))
        reason = ""
        if not service_backbone:
            _blocks, reason = await self._provider_blocks(bridge, cid, goal)
        # 阻塞式 HTTP 推理放到线程，避免卡住 WS 事件循环
        out = await asyncio.to_thread(bridge.plan, cid, goal)
        actions = out.get("actions") or []
        return {"ok": True, "blocks": len(actions), "actions": actions,
                "source": "service" if service_backbone else "provider",
                "degraded": bool(out.get("degraded")),
                "reason": reason if not actions and reason else out.get("reason", "")}

    async def _gui_model(self, conn: "Connection", data: dict) -> dict:
        """兼容旧前端：等价于 gui.plan。"""

        return await self._gui_plan(conn, data)

    def _gui_test(self, conn: "Connection", data: dict) -> dict:
        bridge = get_gui_bridge()
        if bridge is None:
            return {"ok": False, "detail": "运行时桥未就绪"}
        return bridge.test_service(str(data.get("slot") or ""))

    def _health(self, conn: "Connection", data: dict) -> dict:
        return {"ok": True, "tools": len(tool_loader.registry()),
                "workspace": str(config.workspace_dir())}

    async def _update_status(self, conn: "Connection", data: dict) -> dict:
        force = bool(data.get("force", False))
        return await asyncio.to_thread(git_update.info, force)

    def _update_result(self, conn: "Connection", data: dict) -> dict:
        return git_update.read_result()

    async def _update_apply(self, conn: "Connection", data: dict) -> dict:
        import os
        import threading

        import release_update

        # 桌面安装包形态（无 .git）先下载好 Release 资产，再交给独立更新器安装
        asset = None
        if not git_update.is_repo() and release_update.manifest() is not None:
            try:
                asset = await asyncio.to_thread(release_update.prepare)
            except ValueError as exc:
                raise ValueError(str(exc))
        result = await asyncio.to_thread(git_update.start_update, 2.0, asset)
        if not result.get("ok"):
            raise ValueError(result.get("message", "更新失败"))
        # 硬退出前先回收每对话 worker，避免留下孤儿进程
        sup = self._tm.supervisor
        if sup is not None:
            try:
                await sup.shutdown_all()
            except Exception:  # noqa: BLE001 - 关停失败不阻塞更新
                pass
        threading.Timer(2.0, lambda: os._exit(0)).start()
        return result

    # ---- 辅助 ----

    def _find_provider(self, pid: str) -> dict:
        for provider in config.get("providers", []) or []:
            if provider.get("id") == pid:
                return provider
        raise ValueError("提供商不存在")

    # ---- op 映射表 ----

    _HANDLERS: dict[str, Callable] = {
        "auth": None,  # 特殊处理
        "auth.logout": None,
        "auth.password": None,
        "auth.sudo": None,
        "sudo.verify": None,
        "config.get": None,
        "config.put": None,
        "config.reload": None,
        "providers.list": None,
        "providers.add": None,
        "providers.delete": None,
        "providers.models": None,
        "providers.test": None,
        "providers.invoke": None,
        "providers.select": None,
        "providers.model_type": None,
        "providers.classify_models": None,
        "providers.fallback_models": None,
        "models.get": None,
        "tools.list": None,
        "tools.refresh": None,
        "tools.toggle": None,
        "tools.custom_config": None,
        "tools.doc": None,
        "skills.list": None,
        "skill.select": None,
        "prompts.list": None,
        "prompts.add": None,
        "prompts.update": None,
        "prompts.delete": None,
        "vault.list": None,
        "vault.add": None,
        "vault.update": None,
        "vault.delete": None,
        "prompt.get": None,
        "mcp.list": None,
        "mcp.refresh": None,
        "mcp.tools": None,
        "files.list": None,
        "file.read": None,
        "workspaces.list": None,
        "workspace.default": None,
        "chat.send": None,
        "chat.stop": None,
        "chat.attach": None,
        "question.answer": None,
        "conversations.list": None,
        "conversations.get": None,
        "conversations.create": None,
        "conversations.update": None,
        "conversations.delete": None,
        "health": None,
        "update.status": None,
        "update.result": None,
        "update.apply": None,
    }

    def _build_handlers(self) -> dict[str, Callable]:
        """构建 op -> 实际处理函数的映射。"""
        return {
            "auth": self._auth,
            "auth.logout": self._auth_logout,
            "auth.password": self._auth_password,
            "auth.sudo": self._auth_sudo,
            "sudo.verify": self._sudo_verify,
            "config.get": self._config_get,
            "config.put": self._config_put,
            "config.reload": self._config_reload,
            "providers.list": self._providers_list,
            "providers.add": self._providers_add,
            "providers.delete": self._providers_delete,
            "providers.models": self._providers_models,
            "providers.test": self._providers_test,
            "providers.invoke": self._providers_invoke,
            "providers.select": self._providers_select,
            "providers.model_type": self._providers_model_type,
            "providers.classify_models": self._providers_classify_models,
            "providers.fallback_models": self._providers_fallback_models,
            "models.get": self._models_get,
            "tools.list": self._tools_list,
            "tools.refresh": self._tools_refresh,
            "tools.toggle": self._tools_toggle,
            "tools.custom_config": self._tools_custom_config,
            "tools.doc": self._tools_doc,
            "skills.list": self._skills_list,
            "skill.select": self._skill_select,
            "prompts.list": self._prompts_list,
            "prompts.add": self._prompts_add,
            "prompts.update": self._prompts_update,
            "prompts.delete": self._prompts_delete,
            "vault.list": self._vault_list_op,
            "vault.add": self._vault_add,
            "vault.update": self._vault_update,
            "vault.delete": self._vault_delete,
            "prompt.get": self._prompt_get,
            "mcp.list": self._mcp_list,
            "mcp.refresh": self._mcp_refresh,
            "mcp.tools": self._mcp_tools,
            "files.list": self._files_list,
            "file.read": self._file_read,
            "workspaces.list": self._workspaces_list,
            "workspace.default": self._workspace_default,
            "chat.send": self._chat_send,
            "chat.stop": self._chat_stop,
            "chat.attach": self._chat_attach,
            "question.answer": self._question_answer,
            "conversations.list": self._conversations_list,
            "conversations.get": self._conversations_get,
            "conversations.create": self._conversations_create,
            "conversations.update": self._conversations_update,
            "conversations.delete": self._conversations_delete,
            "gui.start": self._gui_start,
            "gui.stop": self._gui_stop,
            "gui.status": self._gui_status,
            "gui.action": self._gui_action,
            "gui.answer": self._gui_answer,
            "gui.barge": self._gui_barge,
            "gui.finish": self._gui_finish,
            "gui.model": self._gui_model,
            "gui.speak": self._gui_speak,
            "gui.services": self._gui_services,
            "gui.plan": self._gui_plan,
            "gui.test": self._gui_test,
            "health": self._health,
            "update.status": self._update_status,
            "update.result": self._update_result,
            "update.apply": self._update_apply,
        }


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #


@dataclass
class Connection:
    websocket: WebSocket
    conn_id: str = field(default_factory=lambda: "c_" + secrets.token_hex(6))
    authenticated: bool = False
    # 认证时使用的 token，用于长连接期间会话过期/撤销后的重新校验
    auth_token: str = ""
    # 该连接当前查看/发起的会话；带 conversation_id 的事件只发给这里的订阅者
    subscriptions: set[str] = field(default_factory=set)
    _send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _auth_checker: Callable[[str], bool] | None = None
    _logout_handler: Callable[[], None] | None = None

    def __hash__(self) -> int:
        return hash(self.conn_id)

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, Connection) and self.conn_id == other.conn_id

    async def send_json(self, data: dict) -> None:
        async with self._send_lock:
            await self.websocket.send_text(json.dumps(data, ensure_ascii=False))

    async def send_raw(self, frame: str) -> None:
        async with self._send_lock:
            await self.websocket.send_text(frame)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        try:
            await self.websocket.close(code=code, reason=reason)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 连接处理
# --------------------------------------------------------------------------- #


async def handle_connection(websocket: WebSocket,
                            auth_checker: Callable[[str], bool] | None = None,
                            logout_handler: Callable[[], None] | None = None,
                            dispatcher: OperationDispatcher | None = None,
                            task_manager: ChatTaskManager | None = None,
                            registry: ConnectionRegistry | None = None) -> None:
    """WS 连接主循环：认证、收发操作帧、心跳、断线清理。"""
    await websocket.accept()
    conn = Connection(websocket=websocket, _auth_checker=auth_checker,
                      _logout_handler=logout_handler)
    await registry.add(conn)
    try:
        async for raw in websocket.iter_text():
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                await conn.send_json({"op": "error", "detail": "帧必须是对象"})
                continue
            op = frame.get("op", "")
            msg_id = frame.get("msg_id", "")

            # 心跳
            if op == "ping":
                await conn.send_json({"op": "pong", "ts": int(time.time())})
                continue

            # 认证
            if op == "auth":
                if conn.authenticated:
                    continue
                token = str(frame.get("token", ""))
                if not token:
                    # 登录 cookie 是 httponly，前端 JS 读不到；从 WS 握手的 cookie 中取
                    try:
                        token = websocket.cookies.get("agents_token", "") or ""
                    except Exception:
                        token = ""
                if auth_checker and not auth_checker(token):
                    await conn.send_json({"op": "auth_result", "ok": False,
                                          "detail": "认证失败"})
                    continue
                conn.authenticated = True
                conn.auth_token = token
                await conn.send_json({"op": "auth_result", "ok": True})
                continue

            # 未认证的请求直接拒绝（resync 也必须先认证，否则会读到其它会话的私有事件）
            if not conn.authenticated and op != "auth":
                await conn.send_json({"op": "error", "msg_id": msg_id,
                                      "detail": "未认证"})
                continue

            if op == "resync":
                # 长连接可能在会话过期/被撤销后仍保持 authenticated=True，回放前重新校验
                if auth_checker and not auth_checker(getattr(conn, "auth_token", "")):
                    conn.authenticated = False
                    conn.subscriptions.clear()
                    await conn.send_json({"op": "error", "msg_id": msg_id,
                                          "detail": "会话已过期，请重新登录"})
                    await conn.close(code=1008)
                    break
                # 重连回放：只回放本连接已订阅会话的缓冲事件与挂起问题，
                # 过滤规则与实时广播的 _visible 保持一致。
                replay: dict = {}
                conv_id = str(frame.get("conversation_id") or frame.get("last_event_id") or "")
                if conv_id and hasattr(conn, "subscriptions"):
                    # 先订阅、再取快照：快照与订阅之间到达的事件通过实时广播补上，不会丢。
                    conn.subscriptions.clear()
                    conn.subscriptions.add(conv_id)
                if task_manager:
                    events = []
                    for cid in list(getattr(conn, "subscriptions", ())):
                        events.extend(task_manager.buffered_events(cid))
                    events = [e for e in events
                              if registry._visible(conn, str(e.get("conversation_id") or ""))]
                    events.sort(key=lambda e: (e.get("ts") or 0, e.get("seq") or 0))
                    if events:
                        replay["events"] = events
                    pending = await task_manager.pending_questions()
                    replay["pending_questions"] = [
                        q for q in pending
                        if registry._visible(conn, str(q.get("conversation_id") or ""))
                    ]
                    replay["running_tasks"] = task_manager.running_states()
                await conn.send_json({"op": "reconnect", **replay})
                continue

            # 高频上行流（屏幕帧 / 音频分片 / 结构化界面信息）：统一时间戳，
            # 与 Action 下行全双工重叠，不走 ack 语义
            if op in ("gui.frame", "gui.audio", "gui.ui"):
                bridge = get_gui_bridge()
                if bridge and gui_enabled():
                    cid = str(frame.get("conversation_id") or "")
                    if cid and hasattr(conn, "subscriptions") and cid in conn.subscriptions:
                        kind = {"gui.frame": "frame", "gui.audio": "audio", "gui.ui": "ui"}[op]
                        bridge.ingest(cid, kind, frame.get("data", {}) or {})
                continue

            if dispatcher:
                await dispatcher.dispatch(conn, op, frame.get("data", {}) or {}, msg_id)

    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        pass
    finally:
        await registry.remove(conn)
        # 连接断开时不取消任务（任务后台继续运行）
        # 仅清理连接相关资源
        try:
            await conn.close()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 模块级单例（在 app.py 中初始化）
# --------------------------------------------------------------------------- #

_registry: ConnectionRegistry | None = None
_task_manager: ChatTaskManager | None = None
_dispatcher: OperationDispatcher | None = None
_supervisor = None
_gui_bridge: GUIBridge | None = None


def init(auth_checker: Callable[[str], bool],
         logout_handler: Callable[[], None],
         supervisor=None) -> tuple[ConnectionRegistry, ChatTaskManager, OperationDispatcher]:
    """初始化模块级单例（由 app.py 在 startup 时调用）。"""
    global _registry, _task_manager, _dispatcher, _supervisor, _gui_bridge
    _supervisor = supervisor
    _registry = ConnectionRegistry()
    _task_manager = ChatTaskManager(_registry, supervisor)
    _dispatcher = OperationDispatcher(_registry, _task_manager)
    _dispatcher._HANDLERS = _dispatcher._build_handlers()
    _gui_bridge = GUIBridge(_registry, BASE_DIR)
    if supervisor is not None:
        _task_manager.set_supervisor(supervisor)
    return _registry, _task_manager, _dispatcher


def get_registry() -> ConnectionRegistry | None:
    return _registry


def get_task_manager() -> ChatTaskManager | None:
    return _task_manager


def get_dispatcher() -> OperationDispatcher | None:
    return _dispatcher


def get_supervisor():
    return _supervisor


def get_gui_bridge() -> GUIBridge | None:
    return _gui_bridge


def create_ws_endpoint():
    """返回 FastAPI WebSocket 路由函数（供 app.py 挂载）。"""

    async def ws_endpoint(websocket: WebSocket):
        await handle_connection(
            websocket,
            auth_checker=_auth_checker,
            logout_handler=_logout_handler,
            dispatcher=_dispatcher,
            task_manager=_task_manager,
            registry=_registry,
        )

    return ws_endpoint


# 由 app.py 注入的认证回调
_auth_checker: Callable[[str], bool] | None = None
_logout_handler: Callable[[], None] | None = None


def set_auth_callbacks(auth_checker: Callable[[str], bool],
                       logout_handler: Callable[[], None]) -> None:
    global _auth_checker, _logout_handler
    _auth_checker = auth_checker
    _logout_handler = logout_handler
