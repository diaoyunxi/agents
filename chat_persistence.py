#!/usr/bin/env python3
"""把 worker 事件流转换成会话文件里的 assistant 消息。

模型流式输出先发若干 ``delta``，本轮结束时才发一个带完整 ``raw`` 的
``message``。只收集 ``message.raw`` 会导致：流式输出到一半被 /stop、子进程
崩溃或主进程意外退出时，前端已经显示的文本永远丢失。这里同时收集 delta，
并把收集器状态原子写到 ``.worker_state/<cid>.pending.json``；主进程意外退出后，
该会话下一次有新消息时先把残留内容补写进会话文件。

落盘：delta、message、error、tool_start、tool_end。
不落盘的事件（系统状态提示，不是消息正文）：thinking、round、round_done、
limit、model_switched、changes、worker.restarted、parse_error、start/end。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

PENDING_VERSION = 1


def pending_path(base_dir: Path, conversation_id: str) -> Path:
    """未落盘收集器的检查点路径（与 worker 快照同目录、不同后缀）。"""
    from worker_state import snapshot_path

    return snapshot_path(base_dir, conversation_id).with_suffix(".pending.json")


class ChatCollector:
    def __init__(self) -> None:
        self.assistant_parts: list[str] = []   # 已闭合轮次（message.raw）
        self.stream_parts: list[str] = []      # 本轮尚未闭合的 delta
        self.notices: list[str] = []           # error 事件（模型/子进程错误提示）
        self.tool_calls: list[dict] = []
        self.tool_results: list[dict] = []

    # ---- 收集 ----

    def collect(self, event: dict) -> None:
        kind = event.get("event")
        if kind == "delta":
            self.stream_parts.append(str(event.get("content") or ""))
        elif kind == "message":
            # raw 是本轮完整文本，delta 只是它的分片；用 raw 覆盖，避免重复。
            self.assistant_parts.append(str(event.get("raw") or ""))
            self.stream_parts.clear()
        elif kind == "error":
            text = str(event.get("message") or "").strip()
            if text:
                self.notices.append("（错误）" + text)
        elif kind == "tool_start":
            call_id = str(event.get("tool_call_id") or "")
            if not call_id:
                call_id = f"auto_{len(self.tool_calls)}_{event.get('ts', 0)}"
            self.tool_calls.append({
                "id": call_id,
                "name": event.get("tool"),
                "arguments": event.get("arguments") or {},
            })
        elif kind == "tool_end":
            call_id = str(event.get("tool_call_id") or "")
            if call_id and not any(c.get("id") == call_id for c in self.tool_calls):
                # 拒绝/超限等提前返回只发了 tool_end，补一条 tool_call 保证可配对
                self.tool_calls.append({
                    "id": call_id,
                    "name": event.get("tool"),
                    "arguments": event.get("arguments") or {},
                })
            self.tool_results.append({
                "tool_call_id": call_id or None,
                "tool": event.get("tool"),
                "output": event.get("output", ""),
                "ok": event.get("ok", False),
            })

    def has_content(self) -> bool:
        return bool(self.assistant_parts or self.stream_parts or self.notices
                    or self.tool_calls or self.tool_results)

    def build_message(self, reason: str = "") -> dict:
        content = "".join(self.assistant_parts) + "".join(self.stream_parts)
        if self.notices:
            content += ("\n\n" if content else "") + "\n".join(self.notices)
        if reason == "cancelled" and content:
            content += "\n\n（任务已停止，以上为中断前生成的部分）"
        elif reason == "crashed" and content:
            content += "\n\n（agent 子进程曾异常退出，已自动重拉并从断点续跑）"
        elif reason == "abandoned":
            content += "\n\n（agent 子进程连续异常退出，已停止自动重拉）"
        elif reason == "interrupted" and content:
            content += "\n\n（服务在生成过程中意外退出，以上为中断前已生成的部分）"
        msg: dict[str, Any] = {"role": "assistant", "content": content}
        if self.tool_calls:
            msg["tool_calls"] = self.tool_calls
        if self.tool_results:
            msg["tool_results"] = self.tool_results
        return msg

    def reset(self) -> None:
        self.assistant_parts = []
        self.stream_parts = []
        self.notices = []
        self.tool_calls = []
        self.tool_results = []

    # ---- 检查点 ----

    def to_dict(self) -> dict:
        return {
            "assistant_parts": self.assistant_parts,
            "stream_parts": self.stream_parts,
            "notices": self.notices,
            "tool_calls": self.tool_calls,
            "tool_results": self.tool_results,
        }

    def persist(self, path: Path) -> None:
        """每个事件后原子写一次；主进程崩溃时最多丢最后一个尚未处理的帧。"""
        payload = {
            "version": PENDING_VERSION,
            "saved_at": time.time(),
            **self.to_dict(),
        }
        try:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as exc:
            print("[落盘检查点] 写入失败，服务意外退出可能丢失本段回复: " + str(exc))

    @classmethod
    def restore(cls, path: Path) -> ChatCollector | None:
        """读取上次主进程意外退出留下的收集器；损坏则丢弃。"""
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            clear_pending(path)
            return None
        if not isinstance(data, dict) or data.get("version") != PENDING_VERSION:
            clear_pending(path)
            return None
        obj = cls()
        for key in ("assistant_parts", "stream_parts", "notices"):
            value = data.get(key)
            if isinstance(value, list):
                setattr(obj, key, [str(v) for v in value])
        for key in ("tool_calls", "tool_results"):
            value = data.get(key)
            if isinstance(value, list):
                setattr(obj, key, [dict(v) for v in value if isinstance(v, dict)])
        return obj if obj.has_content() else None

    @staticmethod
    def discard(path: Path) -> None:
        clear_pending(path)


def clear_pending(path: Path) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


__all__ = ["PENDING_VERSION", "ChatCollector", "clear_pending", "pending_path"]
