#!/usr/bin/env python3
"""Worker 监督器（运行在主进程）：每对话一个 agent 子进程，崩溃自动重拉续跑。

主进程不再执行 agent 循环，只负责：
- fork（跨平台 spawn）独立进程并维护内部 WebSocket 长连接；
- 把 worker 的事件/结束帧转发给 ChatTaskManager 的事件队列；
- 监测进程退出：非预期退出按指数退避重拉，新 worker 读快照自动续跑当前轮；
- 空闲 TTL 回收、主动停止、问题回答转发、主进程退出时统一收尾。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

import config
from worker_state import ResumeHook, snapshot_path

FrameHandler = Callable[[str, str, dict], Awaitable[None]]

MAX_LOG_BYTES = 2 * 1024 * 1024


@dataclass
class WorkerState:
    cid: str
    session: str = ""
    proc: subprocess.Popen[bytes] | None = None
    conn: WebSocket | None = None
    busy: bool = False
    last_active: float = field(default_factory=time.time)
    disconnected_at: float | None = None
    pending: list[dict] = field(default_factory=list)
    restarted: int = 0


def _safe(name: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "_" for c in str(name))


class WorkerSupervisor:
    def __init__(self, base_dir: Path, on_frame: FrameHandler,
                 host: str, port: int, token: str) -> None:
        self.base_dir = Path(base_dir)
        self._on_frame = on_frame
        self.host = host
        self.port = int(port)
        self.token = token
        self.log_dir = self.base_dir / "worker_logs"
        self._workers: dict[str, WorkerState] = {}
        self._lock = asyncio.Lock()
        self._expected_exit: set[str] = set()
        self._crash_handling: set[str] = set()
        self._crash_counts: dict[str, int] = {}
        self._monitor: asyncio.Task | None = None
        self._closed = False

    # ---- 配置 ----

    @staticmethod
    def _cfg(key: str, default: float) -> float:
        try:
            return float(config.get("worker." + key, default) or default)
        except (TypeError, ValueError):
            return default

    @property
    def idle_ttl(self) -> float:
        return max(30.0, self._cfg("idle_ttl", 600))

    @property
    def max_restarts(self) -> int:
        return max(0, int(self._cfg("max_restarts", 5)))

    @property
    def restart_backoff(self) -> float:
        return max(0.01, self._cfg("restart_backoff", 1.0))

    @property
    def restart_cap(self) -> float:
        return max(self.restart_backoff, self._cfg("restart_cap", 60.0))

    # ---- 生命周期 ----

    async def start(self) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        if self._monitor is None or self._monitor.done():
            self._monitor = asyncio.create_task(self._monitor_loop(), name="worker-monitor")

    async def shutdown_all(self) -> None:
        self._closed = True
        if self._monitor is not None:
            self._monitor.cancel()
        async with self._lock:
            cids = list(self._workers)
            self._expected_exit.update(cids)
        for cid in cids:
            await self._send(cid, {"op": "worker.shutdown", "cid": cid})
        for cid in cids:
            await self._terminate(cid)
        async with self._lock:
            self._workers.clear()

    # ---- 内部 WS 服务端 ----

    async def serve_connection(self, ws: WebSocket) -> None:
        """app.py 的 /internal/worker 端点直接委托到这里。"""
        await ws.accept()
        cid = ""
        attached = False
        try:
            async for raw in ws.iter_text():
                try:
                    frame = json.loads(raw)
                except (json.JSONDecodeError, TypeError):
                    continue
                if not attached:
                    if frame.get("op") != "internal.auth" or not hmac.compare_digest(
                            str(frame.get("token") or ""), self.token):
                        await ws.close(code=1008, reason="unauthorized")
                        return
                    cid = str(frame.get("cid") or "")
                    if not cid:
                        await ws.close(code=1008, reason="missing cid")
                        return
                    async with self._lock:
                        state = self._workers.get(cid)
                        if state is None:
                            state = WorkerState(cid=cid)
                            self._workers[cid] = state
                        state.conn = ws
                        state.session = str(frame.get("session") or state.session)
                        state.disconnected_at = None
                        state.last_active = time.time()
                    attached = True
                    await ws.send_text(json.dumps({"op": "internal.auth_result", "ok": True}))
                    continue
                await self._on_worker_frame(cid, frame)
        except WebSocketDisconnect:
            pass
        except Exception:  # noqa: S110  # 断连清理交给 _detach / monitor
            pass
        finally:
            if attached:
                await self._detach(cid, ws)

    async def _on_worker_frame(self, cid: str, frame: dict) -> None:
        op = frame.get("op", "")
        async with self._lock:
            state = self._workers.get(cid)
        if state is None:
            return
        if op == "worker.ready":
            state.last_active = time.time()
            return
        if op == "worker.pending_reply":
            state.pending = list(frame.get("questions") or [])
            return
        if op == "worker.answer_ack":
            return
        if op == "worker.resumed":
            state.busy = True
            await self._deliver(cid, "resumed", {"session_id": frame.get("session_id") or ""})
            return
        if op == "worker.event":
            event = frame.get("event") or {}
            state.last_active = time.time()
            await self._deliver(cid, "event", event)
            return
        if op == "worker.finished":
            state.busy = False
            state.last_active = time.time()
            reason = str(frame.get("reason") or "completed")
            if reason == "completed":
                async with self._lock:
                    self._crash_counts.pop(cid, None)
            await self._deliver(cid, "finished", {"reason": reason,
                                                  "session_id": frame.get("session_id") or ""})
            return

    async def _deliver(self, cid: str, kind: str, payload: dict) -> None:
        try:
            await self._on_frame(cid, kind, payload)
        except Exception as exc:
            print(f"[supervisor] 转发帧失败 {cid}/{kind}: {exc}")

    async def _detach(self, cid: str, ws: WebSocket) -> None:
        """只清理连接引用。是否崩溃由 monitor 统一判定，避免 shutdown 竞态误杀。"""
        async with self._lock:
            state = self._workers.get(cid)
            if state is not None and state.conn is ws:
                state.conn = None
                state.disconnected_at = time.time()

    # ---- 进程管理 ----

    def _spawn_cmd(self, cid: str, session: str) -> list[str]:
        url = f"ws://{self.host}:{self.port}/internal/worker"
        return [
            sys.executable, str(self.base_dir / "agent_worker.py"),
            "--cid", cid,
            "--session", session,
            "--url", url,
            "--token", self.token,
            "--snapshot", str(snapshot_path(self.base_dir, cid)),
        ]

    async def _spawn(self, cid: str, session: str) -> WorkerState:
        cmd = self._spawn_cmd(cid, session)
        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        log_path = self.log_dir / (_safe(cid) + ".log")
        try:
            if log_path.exists() and log_path.stat().st_size > MAX_LOG_BYTES:
                log_path.write_text("", encoding="utf-8")
            handle = log_path.open("a", encoding="utf-8")
        except OSError:
            handle = None
        kwargs: dict[str, Any] = {
            "cwd": str(self.base_dir),
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": handle if handle is not None else subprocess.DEVNULL,
            "stderr": subprocess.STDOUT if handle is not None else subprocess.DEVNULL,
        }
        if os.name == "nt":  # pragma: no cover
            kwargs["creationflags"] = (getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                                       | getattr(subprocess, "DETACHED_PROCESS", 0))
        else:
            kwargs["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kwargs)
        finally:
            if handle is not None:
                handle.close()  # 子进程已继承 fd，父进程无需持有
        async with self._lock:
            state = self._workers.get(cid)
            if state is None:
                state = WorkerState(cid=cid)
                self._workers[cid] = state
            state.proc = proc
            state.session = session
            state.conn = None
            state.last_active = time.time()
            self._expected_exit.discard(cid)
        return state

    async def _ensure_worker(self, cid: str, session: str) -> WorkerState:
        async with self._lock:
            state = self._workers.get(cid)
            alive = state is not None and state.proc is not None and state.proc.poll() is None
        if not alive:
            state = await self._spawn(cid, session)
        else:
            state.session = session
        return state

    async def _wait_ready(self, cid: str, timeout: float = 20.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            async with self._lock:
                state = self._workers.get(cid)
                ready = state is not None and state.conn is not None
                dead = state is not None and state.proc is not None and state.proc.poll() is not None
            if ready:
                return True
            if dead and not ready:
                return False
            await asyncio.sleep(0.05)
        return False

    async def run(self, cid: str, payload: dict, session: str) -> bool:
        await self._ensure_worker(cid, session)
        if not await self._wait_ready(cid):
            return False
        async with self._lock:
            state = self._workers.get(cid)
            if state is not None:
                state.busy = True
                state.last_active = time.time()
        return await self._send(cid, {"op": "worker.run", "cid": cid,
                                      "session": session, "payload": payload})

    async def _send(self, cid: str, frame: dict) -> bool:
        async with self._lock:
            state = self._workers.get(cid)
            ws = state.conn if state is not None else None
        if ws is None:
            return False
        try:
            await ws.send_text(json.dumps(frame, ensure_ascii=False))
            return True
        except Exception:
            return False

    async def stop(self, cid: str) -> bool:
        ok = await self._send(cid, {"op": "worker.stop", "cid": cid})
        async with self._lock:
            state = self._workers.get(cid)
            if state is not None:
                state.busy = False
                state.last_active = time.time()
        return ok

    async def answer(self, qid: str, answer: Any) -> bool:
        async with self._lock:
            target = next((cid for cid, st in self._workers.items()
                           if any(str(q.get("id")) == str(qid) for q in st.pending)), "")
        if not target:
            return False
        return await self._send(target, {"op": "worker.answer", "cid": target,
                                         "qid": qid, "answer": answer})

    async def pending_questions(self) -> list[dict]:
        async with self._lock:
            out = []
            for state in self._workers.values():
                out.extend(dict(q, conversation_id=state.cid) for q in state.pending)
            return out

    def worker_count(self) -> int:
        return len(self._workers)

    def restart_counts(self) -> dict[str, int]:
        return dict(self._crash_counts)

    # ---- 崩溃检测与重拉 ----

    async def _terminate(self, cid: str) -> None:
        async with self._lock:
            state = self._workers.get(cid)
            proc = state.proc if state is not None else None
        if proc is None or proc.poll() is not None:
            return
        try:
            proc.terminate()
        except OSError:
            pass
        for _ in range(20):
            if proc.poll() is not None:
                break
            await asyncio.sleep(0.05)
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    async def _handle_crash(self, cid: str, exit_code: int | None) -> None:
        async with self._lock:
            if cid in self._crash_handling or cid in self._expected_exit or self._closed:
                return
            self._crash_handling.add(cid)
            state = self._workers.get(cid)
            session = state.session if state is not None else ""
            count = self._crash_counts.get(cid, 0) + 1
            self._crash_counts[cid] = count
            if state is not None:
                state.conn = None
                state.busy = True  # 续跑期间不允许空闲回收
        try:
            print(f"[supervisor] worker 异常退出 cid={cid} code={exit_code}，第 {count} 次重拉")
            if count > self.max_restarts:
                async with self._lock:
                    # 停止重拉后必须标记预期退出：崩溃的进程对象仍留在 state.proc 里，
                    # 而 _check_workers 每 0.4s 都会看到 poll() 非空并再次进入本函数，
                    # 导致崩溃计数无限增长、error/finished 帧被反复投递。
                    self._expected_exit.add(cid)
                    state = self._workers.get(cid)
                    if state is not None:
                        state.busy = False
                await self._deliver(cid, "event", {
                    "event": "error",
                    "message": f"agent 子进程连续 {count} 次异常退出，已停止自动重拉；请查看 worker_logs/{_safe(cid)}.log",
                })
                await self._deliver(cid, "finished", {"reason": "worker_crashed"})
                return
            delay = min(self.restart_backoff * (2 ** (count - 1)), self.restart_cap)
            await self._deliver(cid, "event", {
                "event": "worker.restarted",
                "conversation_id": cid,
                "attempt": count,
                "retry_in": round(delay, 2),
                "reason": "worker_crashed",
                "message": f"agent 子进程异常退出（code={exit_code}），{round(delay, 2)} 秒后自动重拉并从断点续跑",
                "ts": int(time.time()),
            })
            await asyncio.sleep(delay)
            # 让 ChatTaskManager 保留已生成内容，但不结束事件流：续跑事件会接上
            await self._deliver(cid, "flush", {"reason": "worker_crashed"})
            if not session:
                session = ResumeHook.read_run_id(snapshot_path(self.base_dir, cid))
            await self._spawn(cid, session)
        finally:
            async with self._lock:
                self._crash_handling.discard(cid)

    async def _monitor_loop(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(0.4)
                await self._check_workers()
        except asyncio.CancelledError:
            pass

    async def _check_workers(self) -> None:
        if self._closed:
            return
        async with self._lock:
            snapshot = [(cid, st.proc, st.conn, st.busy, st.last_active,
                         st.disconnected_at) for cid, st in self._workers.items()]
            expected = set(self._expected_exit)
        for cid, proc, conn, busy, last_active, disconnected_at in snapshot:
            if cid in expected or self._closed:
                continue
            if proc is not None and proc.poll() is not None:
                if conn is not None:
                    try:
                        await conn.close(code=1011, reason="worker crashed")
                    except Exception:  # noqa: S110  # 进程已崩溃，关连接失败可忽略
                        pass
                await self._handle_crash(cid, proc.returncode)
                continue
            if (conn is None and proc is not None and disconnected_at is not None
                    and time.time() - disconnected_at > 3.0):
                # WS 断了但进程还活着且未重连：终止后下一轮按崩溃重拉
                try:
                    proc.terminate()
                except OSError:
                    pass
                continue
            if not busy and time.time() - last_active > self.idle_ttl:
                # 空闲回收：标记预期退出，发 shutdown 让 worker 干净退出。
                # 旧条件额外要求 conn is None，但 _send 恰恰需要 conn 才能把
                # shutdown 帧送出去；结果在线但空闲的 worker 永远不会被回收，
                # idle_ttl 形同虚设，且 shutdown 分支事实上不可达。
                async with self._lock:
                    self._expected_exit.add(cid)
                await self._send(cid, {"op": "worker.shutdown", "cid": cid})
                await self._terminate(cid)


__all__ = ["WorkerState", "WorkerSupervisor"]
