#!/usr/bin/env python3
"""单对话 agent 子进程：由 worker_supervisor 拉起，一个进程只服务一个 conversation_id。

主进程（uvicorn）只做连接/配置/会话/事件广播，不再执行 agent 循环。本进程内
才发生：AI 调用、429 指数退避、自动模型故障切换、工具执行、MCP 连接、技能选择、
挂起提问。这些状态都在本进程内存，崩溃后由主进程按快照自动重拉并续跑。

内部 WS 帧（主 → worker）：
  worker.run / worker.stop / worker.answer / worker.pending / worker.shutdown
内部 WS 帧（worker → 主）：
  worker.ready / worker.resumed / worker.event / worker.finished / worker.pending_reply

测试钩子（仅用于集成测试，生产不设置）：
  AGENTS_WORKER_FAKE_RUNTIME=1  用内置生成器代替 agent_runtime.run_chat，不调真实模型
  AGENTS_WORKER_CRASH_AFTER=N   产出第 N 个事件后 os._exit(7) 模拟进程崩溃
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

import websockets

import config
import interaction
from worker_state import ResumeHook

BASE_DIR = Path(__file__).resolve().parent


def _frame(op: str, cid: str, **kwargs: Any) -> str:
    return json.dumps({"op": op, "cid": cid, **kwargs}, ensure_ascii=False)


def _pending() -> list[dict]:
    """带上本会话 ID，供主进程 resync/attach 汇总。"""
    return [dict(item, conversation_id=WORKER_CID)
            for item in interaction.pending_questions()]


async def _fake_run_chat(payload: dict, hook: ResumeHook) -> Any:
    """测试用运行时：不接触真实 AI / 工具，但照样写检查点，用于验证跨进程续跑。"""
    snap = hook.resume()
    resumed = snap is not None
    start_round = max(1, int((snap or {}).get("round_index") or 1))
    message = str(payload.get("message") or (snap or {}).get("user_input") or "")
    # 只在首次运行模拟崩溃；重拉后的续跑必须能正常完成，便于端到端验证
    crash_after = 0 if resumed else int(os.environ.get("AGENTS_WORKER_CRASH_AFTER") or 0)
    emitted = 0

    async def _yield(event: dict) -> Any:
        nonlocal emitted
        emitted += 1
        if crash_after and emitted == crash_after:
            os._exit(7)  # 硬崩溃：不写清理逻辑，模拟 segfault / kill -9
        return event

    for round_index in range(start_round, 4):
        hook.checkpoint({
            "round_index": round_index,
            "messages": [{"role": "system", "content": "fake"},
                         {"role": "user", "content": message}],
            "user_input": message,
            "workspace": str(payload.get("workspace") or ""),
            "provider_id": "", "model": "", "mode": "",
            "skill_names": None, "selected_skills": [], "skill_note": "",
            "system": "fake", "limits": {}, "started": 0,
            "tools": [], "enabled_tool_names": [], "dynamic_tool_names": [],
            "history_tool_names": [], "changes": [],
            "total_calls": 0, "idle_streak": 0, "parse_streak": 0,
            "chosen_model": "", "model_type": "",
        })
        yield await _yield({"event": "round", "index": round_index})
        yield await _yield({"event": "delta", "content": "fake-" + str(round_index)})
        yield await _yield({"event": "message", "raw": "fake-" + str(round_index),
                            "segments": [], "tool_calls": 0, "parse_errors": 0})
        yield await _yield({"event": "tool_start", "tool": "fake_tool", "arguments": {},
                            "tool_call_id": "fake_" + str(round_index)})
        yield await _yield({"event": "tool_end", "tool": "fake_tool", "arguments": {},
                            "tool_call_id": "fake_" + str(round_index), "ok": True,
                            "output": "ok-" + str(round_index)})
        break
    yield await _yield({"event": "end", "reason": "completed", "detail": "",
                        "calls": 0, "changes": [], "elapsed_ms": 0})
    hook.clear()


class Worker:
    def __init__(self, args: argparse.Namespace, ws: Any) -> None:
        self.args = args
        self.ws = ws
        self.cid = args.cid
        self.session = args.session
        self.hook = ResumeHook(Path(args.snapshot), args.session)
        self.task: asyncio.Task | None = None
        self.payload: dict | None = None
        self.stopping = False

    async def send(self, op: str, **kwargs: Any) -> None:
        try:
            await self.ws.send(_frame(op, self.cid, **kwargs))
        except Exception:  # noqa: S110  # 连接断开由主进程监督器统一处理
            pass

    async def _emit_pending(self) -> None:
        await self.send("worker.pending_reply", questions=_pending())

    async def _execute(self, payload: dict, resumed: bool = False) -> None:
        """跑一轮 agent 循环，把事件逐条推给主进程。"""
        self.payload = payload
        hook = self.hook
        if not resumed:
            # 新的用户消息：旧快照（若存在）属于上一轮，必须作废
            hook.clear()
        else:
            await self.send("worker.resumed", session_id=self.session)

        source = _fake_run_chat(payload, hook) if os.environ.get("AGENTS_WORKER_FAKE_RUNTIME") else None
        if source is None:
            import agent_runtime

            workspace = str(payload.get("workspace") or "")
            with config.use_workspace(workspace):
                source = agent_runtime.run_chat(
                    str(payload.get("message") or ""),
                    payload.get("history") or [],
                    str(payload.get("provider_id") or ""),
                    str(payload.get("model") or ""),
                    skill_names=payload.get("skills"),
                    mode=str(payload.get("mode") or ""),
                    hook=hook,
                )
                await self._stream(source)
            return
        await self._stream(source)

    async def _stream(self, source: Any) -> None:
        reason = "completed"
        try:
            async for event in source:
                await self.send("worker.event", event=event)
                if event.get("event") == "question":
                    await self._emit_pending()
        except asyncio.CancelledError:
            reason = "cancelled"
            self.hook.clear()  # 主动停止不续跑
        except BaseException as exc:
            reason = "error"
            traceback.print_exc()
            await self.send("worker.event", event={"event": "error", "message": str(exc)})
            # 保留快照，让重拉后的 worker 从断点续跑
        finally:
            await self.send("worker.finished", reason=reason, session_id=self.session)
            await self._emit_pending()
            self.task = None

    async def handle(self, frame: dict) -> bool:
        """返回 False 表示进程应退出。"""
        op = frame.get("op", "")
        if op == "worker.run":
            if self.task is not None and not self.task.done():
                await self.send("worker.finished", reason="busy", session_id=self.session)
                return True
            self.stopping = False
            payload = frame.get("payload") or {}
            self.task = asyncio.create_task(self._execute(dict(payload)))
        elif op == "worker.stop":
            self.stopping = True
            if self.task is not None and not self.task.done():
                self.task.cancel()
        elif op == "worker.answer":
            qid = str(frame.get("qid") or "")
            answer = frame.get("answer")
            ok = interaction.resolve(qid, answer)
            await self.send("worker.answer_ack", qid=qid, ok=ok)
            await self._emit_pending()
        elif op == "worker.pending":
            await self._emit_pending()
        elif op == "worker.shutdown":
            self.stopping = True
            if self.task is not None and not self.task.done():
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
            return False
        return True

    async def loop(self) -> None:
        # 崩溃重拉：快照还在 → 不等主进程发 run，直接从断点自动续跑
        if self.hook.resume() is not None:
            await self.send("worker.ready", session_id=self.session, resumed=True)
            self.task = asyncio.create_task(self._execute({}, resumed=True))
        else:
            await self.send("worker.ready", session_id=self.session, resumed=False)
        async for raw in self.ws:
            try:
                frame = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not await self.handle(frame):
                break
        if self.task is not None and not self.task.done():
            self.task.cancel()


async def main() -> int:
    parser = argparse.ArgumentParser(description="Agents 单对话 agent 子进程")
    parser.add_argument("--cid", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--snapshot", required=True)
    args = parser.parse_args()

    global WORKER_CID
    WORKER_CID = args.cid

    try:
        async with websockets.connect(args.url, ping_interval=20, ping_timeout=20,
                                      open_timeout=15, max_size=32 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"op": "internal.auth", "token": args.token,
                                      "cid": args.cid, "session": args.session}))
            try:
                reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
            except (asyncio.TimeoutError, json.JSONDecodeError, TypeError):
                return 3
            if not reply.get("ok"):
                return 4
            worker = Worker(args, ws)
            await worker.loop()
    except Exception as exc:
        print("[worker] 连接主进程失败: " + str(exc), file=sys.stderr)
        return 2
    return 0


WORKER_CID = ""

if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
