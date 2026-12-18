"""对话持久化：管理 chat/ 目录下的 JSON 对话文件。

后端直接读写，替代原先由前端维护 history 数组 + 定期 PUT 保存的模式。
守护进程与 CLI 可能跨进程写同一个会话，因此这里统一使用「排他文件锁 + 临时文件原子替换」，
保证不会丢写、也不会读到写了一半的 JSON。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

CHAT_DIR = Path(__file__).resolve().parent / "chat"

# 对话模式（写入对话文件）：
#   simple 极简模式（提示词≤15字，仅终端工具+stop）
#   main   一般主对话（默认）
#   sub    subagent 对话（由 task 工具创建，禁用 task 工具）
#   lead   统一调度模式（只暴露 task 工具，负责派发子任务）
CONVERSATION_MODES = ("simple", "main", "sub", "lead")


def normalize_mode(value: Any, default: str = "main") -> str:
    """把任意输入规范化为合法模式；非法/空值回落到 default。"""

    mode = str(value or "").strip().lower()
    if mode in CONVERSATION_MODES:
        return mode
    # 兼容旧值：minimal 等价 simple；normal/标准 等价 main
    if mode in ("minimal", "极简"):
        return "simple"
    if mode in ("normal", "标准"):
        return "main"
    return default


def _chat_dir() -> Path:
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    return CHAT_DIR


def _conv_path(cid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]", "", str(cid))
    if not safe:
        raise ValueError("非法的对话 ID")
    return _chat_dir() / f"{safe}.json"


@contextmanager
def _locked(cid: str) -> Iterator[Path]:
    """对指定对话加排他文件锁，yield 数据文件路径。"""
    path = _conv_path(cid)
    lock_path = path.with_name(path.stem + ".lock")
    with lock_path.open("a+b") as lock_file:
        if os.name == "nt":  # pragma: no cover - Windows 走 msvcrt
            import msvcrt

            lock_file.seek(0)
            if not lock_file.read(1):
                lock_file.write(b"0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield path
        finally:
            if os.name == "nt":  # pragma: no cover
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _read_unlocked(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_write(path: Path, conv: dict) -> None:
    """先写临时文件再 replace，读者永远只看到完整旧版或完整新版。"""
    text = json.dumps(conv, ensure_ascii=False, indent=2)
    tmp = path.with_name(path.name + ".tmp-" + secrets.token_hex(4))
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _normalize(conv: dict) -> dict:
    """校验并规范化对话字段（在持锁状态下调用）。"""
    import config

    cid = str(conv.get("id", ""))
    _conv_path(cid)  # 校验 ID 合法性
    conv["mode"] = normalize_mode(conv.get("mode"), "main")
    if "title" in conv:
        conv["title"] = str(conv["title"]).strip() or conv.get("title", "新对话")
    if "workspace" in conv:
        ws = str(conv.get("workspace") or "").strip()
        if ws:
            try:
                resolved = config.resolve_workspace(ws)
            except config.WorkspaceError as exc:
                raise ValueError(f"对话工作区路径不合法：{exc}")
            if not resolved.is_dir():
                raise ValueError(f"对话工作区目录不存在：{resolved}")
        conv["workspace"] = ws
    if "messages" in conv:
        # 规范化消息：保留 user/assistant 角色与 tool_calls / tool_results
        new_msgs = []
        for m in (conv["messages"] or []):
            if not isinstance(m, dict):
                continue
            role = m.get("role")
            if role not in ("user", "assistant"):
                continue
            entry = {"role": role, "content": str(m.get("content", ""))}
            if m.get("tool_calls"):
                entry["tool_calls"] = m["tool_calls"]
            if m.get("tool_results"):
                entry["tool_results"] = m["tool_results"]
            new_msgs.append(entry)
        conv["messages"] = new_msgs
    conv["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return conv


def create(cid: str = "", title: str = "新对话", workspace: str = "",
           mode: str = "main") -> dict:
    """新建对话并落盘，返回对话字典。workspace 非空时校验目录存在。

    `mode` 写入对话文件：simple 极简 / main 一般主对话（默认）/ sub subagent / lead 统一调度。
    """
    cid = str(cid or secrets.token_hex(8))
    with _locked(cid) as path:
        conv = {
            "id": cid,
            "title": str(title).strip() or "新对话",
            "workspace": str(workspace or "").strip(),
            "mode": normalize_mode(mode, "main"),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "messages": [],
        }
        _normalize(conv)
        _atomic_write(path, conv)
        return conv


def get(cid: str) -> dict | None:
    """读取对话；不存在返回 None。原子替换保证不会读到半截 JSON。"""
    try:
        path = _conv_path(cid)
    except ValueError:
        return None
    return _read_unlocked(path)


def save(conv: dict) -> dict:
    """整体写回对话（更新 title / workspace / messages / updated_at）。

    调用方若持有的是旧快照，请改用 update() / append_message()，避免在锁外做
    「读-改-写」导致跨进程丢更新。
    """
    cid = str(conv.get("id", ""))
    with _locked(cid) as path:
        _normalize(conv)
        _atomic_write(path, conv)
        return conv


def update(cid: str, **changes) -> dict | None:
    """在锁内读取最新对话、应用字段变更并写回，避免用旧快照覆盖并发写入。"""
    with _locked(cid) as path:
        conv = _read_unlocked(path)
        if conv is None:
            return None
        conv.update(changes)
        _normalize(conv)
        _atomic_write(path, conv)
        return conv


def append_message(cid: str, message: dict, title: str | None = None) -> dict | None:
    """在锁内向对话追加一条消息；对话不存在时返回 None。"""
    with _locked(cid) as path:
        conv = _read_unlocked(path)
        if conv is None:
            return None
        conv.setdefault("messages", []).append(message)
        if title and (not conv.get("title") or conv["title"] == "新对话"):
            conv["title"] = title
        _normalize(conv)
        _atomic_write(path, conv)
        return conv


def list_conversations() -> list[dict]:
    """列出所有对话，按更新时间倒序。"""
    items = []
    for p in sorted(_chat_dir().glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        data = _read_unlocked(p)
        if data is None:
            continue
        items.append({
            "id": data.get("id", p.stem),
            "title": data.get("title", "未命名对话"),
            "workspace": data.get("workspace", ""),
            "mode": normalize_mode(data.get("mode"), "main"),
            "created_at": data.get("created_at", ""),
            "updated_at": data.get("updated_at", ""),
            "message_count": len(data.get("messages", [])),
        })
    return items


def delete(cid: str) -> bool:
    """删除对话文件；返回是否存在过。"""
    try:
        with _locked(cid) as path:
            if path.exists():
                path.unlink()
                return True
            return False
    except ValueError:
        return False
