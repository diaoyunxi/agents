#!/usr/bin/env python3
"""对话子进程的状态快照：worker 崩溃后由 supervisor 重拉，从最近轮断点自动续跑。

快照由 :class:`ResumeHook` 以「临时文件 + 原子替换」方式写在 ``.worker_state/`` 下，
每个对话一个文件。只保存可 JSON 序列化的运行态（messages / 轮次 / 计数 / 工具
schema / 运行参数），不保存事件流本身。

断点粒度为一轮开始：AI 请求之前会写一次快照。恢复时从该轮重新请求模型并
重新执行本轮工具，因此**本轮内已经产生副作用的工具可能被重复执行**（用户
选择自动续跑时已知悉此代价）。已回灌到 messages 的历史轮次不会重跑。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

SNAPSHOT_VERSION = 2


def snapshot_path(base_dir: Path, conversation_id: str) -> Path:
    """快照文件名按会话 ID 做安全化，避免路径穿越。"""
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(conversation_id))
    return Path(base_dir) / ".worker_state" / (safe + ".json")


class ResumeHook:
    """传给 ``agent_runtime.run_chat(hook=...)`` 的检查点钩子。

    ``run_id`` 用主进程分配的 session_id：新一轮对话会生成新的 session_id，
    旧快照因 run_id 不匹配自动作废，避免误把上轮状态续到新消息上。
    """

    def __init__(self, path: Path, run_id: str) -> None:
        self.path = Path(path)
        self.run_id = str(run_id)
        self.checkpoints = 0

    def resume(self) -> dict[str, Any] | None:
        """读取有效快照；损坏、版本不符、run_id 不符或无 messages 时返回 None。"""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            self.clear()
            return None
        if not isinstance(data, dict):
            self.clear()
            return None
        if (data.get("version") != SNAPSHOT_VERSION
                or data.get("run_id") != self.run_id
                or not isinstance(data.get("messages"), list)
                or not data.get("messages")):
            self.clear()
            return None
        return data

    def checkpoint(self, state: dict[str, Any]) -> None:
        """在安全点覆盖写快照（原子替换，崩溃不会留下半个文件）。"""
        payload = {
            "version": SNAPSHOT_VERSION,
            "run_id": self.run_id,
            "saved_at": time.time(),
            **state,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
            self.checkpoints += 1
        except OSError as exc:  # 快照失败不阻断对话，只是失去续跑能力
            print("[worker] 快照写入失败，本轮无法自动续跑: " + str(exc))

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def read_run_id(path: Path) -> str:
        """读取快照里的 session_id（主进程重启后重建 supervisor 时可用）。"""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            return str(data.get("run_id") or "")
        except (OSError, ValueError, json.JSONDecodeError):
            return ""


__all__ = ["SNAPSHOT_VERSION", "ResumeHook", "snapshot_path"]
