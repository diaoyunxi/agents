#!/usr/bin/env python3
"""CLI 到守护进程的 WebSocket 客户端。

后台线程负责收帧，主线程通过 ``call()`` 发送操作并等待 ack；
任务事件通过 ``on_event`` 回调交给调用方（CLI 放入队列按需渲染）。
"""
from __future__ import annotations

import json
import threading
import uuid
from typing import Any, Callable


class DaemonClient:
    def __init__(self, uri: str, token: str,
                 on_event: Callable[[dict], None] | None = None) -> None:
        self.uri = uri
        self.token = token
        self.on_event = on_event
        self.connected = False
        self._ws: Any = None
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._auth_event = threading.Event()
        self._auth_ok = False
        self._thread: threading.Thread | None = None

    def connect(self, timeout: float = 10.0) -> None:
        from websockets.sync.client import connect as ws_connect

        # 守护进程执行耗时工具时事件循环可能短暂繁忙；关闭客户端 keepalive
        # 以免 ping 超时被误判为断线。close_timeout 缩短，退出时不被对端未回
        # close frame 卡住。
        self._ws = ws_connect(self.uri, open_timeout=timeout,
                              ping_interval=None, close_timeout=2.0)
        self.connected = True
        self._thread = threading.Thread(target=self._read_loop, name="daemon-ws", daemon=True)
        self._thread.start()
        # ws_server.handle_connection 从帧顶层读取 token（Web 前端同样如此）
        self._send({"op": "auth", "msg_id": "auth", "token": self.token,
                    "data": {"token": self.token}})
        if not self._auth_event.wait(timeout):
            raise RuntimeError("守护进程认证超时")
        if not self._auth_ok:
            raise RuntimeError("守护进程认证失败，请检查 .daemon_token")

    def _send(self, frame: dict) -> None:
        with self._lock:
            if self._ws is None:
                raise RuntimeError("未连接守护进程")
            self._ws.send(json.dumps(frame, ensure_ascii=False))

    def call(self, op: str, data: dict | None = None, timeout: float = 60.0) -> Any:
        msg_id = uuid.uuid4().hex
        slot: dict[str, Any] = {"event": threading.Event(), "data": None, "detail": ""}
        self._pending[msg_id] = slot
        try:
            self._send({"op": op, "msg_id": msg_id, "data": data or {}})
            if not slot["event"].wait(timeout):
                raise TimeoutError("操作 {0} 超时".format(op))
            if slot["detail"]:
                raise RuntimeError(slot["detail"])
            return slot["data"]
        finally:
            self._pending.pop(msg_id, None)

    def _read_loop(self) -> None:
        try:
            for raw in self._ws:
                try:
                    frame = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                op = frame.get("op")
                if op == "auth_result":
                    self._auth_ok = bool(frame.get("ok"))
                    self._auth_event.set()
                    continue
                msg_id = str(frame.get("msg_id") or "")
                if op in ("ack", "error") and msg_id in self._pending:
                    slot = self._pending[msg_id]
                    slot["data"] = frame.get("data")
                    slot["detail"] = str(frame.get("detail") or "")
                    slot["event"].set()
                    continue
                if "event" in frame and self.on_event:
                    self.on_event(frame)
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.connected = False
            for slot in list(self._pending.values()):
                slot["detail"] = slot["detail"] or "与守护进程的连接已断开"
                slot["event"].set()

    def close(self) -> None:
        self.connected = False
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:  # noqa: BLE001
            pass
