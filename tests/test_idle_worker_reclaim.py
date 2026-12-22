#!/usr/bin/env python3
"""回归：空闲 TTL 必须能回收「仍连着内部 WS」的 agent worker。

旧 _check_workers 的空闲分支要求 conn is None，而发 worker.shutdown 恰恰需要
conn；结果在线但长时间无事件的 worker 永远不被回收，idle_ttl 形同虚设。
这里用假的 proc / WebSocket 直接驱动 _check_workers，不需要真实子进程。

运行：python -m pytest -q test_idle_worker_reclaim.py
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from worker_supervisor import WorkerState, WorkerSupervisor


class FakeProc:
    def __init__(self) -> None:
        self.terminated = False
        self.killed = False

    def poll(self):
        return 0 if self.terminated or self.killed else None

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    returncode = 0


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, **kwargs) -> None:
        pass


class IdleReclaimTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        async def on_frame(cid, kind, payload):
            return None

        self.sup = WorkerSupervisor(Path(self.tmp.name), on_frame, "127.0.0.1", 0, "token")
        # 空闲 TTL 下限 30s；让 last_active 足够旧以稳定触发
        self.old = time.time() - 100000

    def _attach(self, *, busy=False, conn=None, proc=None, disconnected_at=None):
        proc = proc or FakeProc()
        conn = conn if conn is not None else FakeWS()
        state = WorkerState(cid="c1", proc=proc, conn=conn, busy=busy,
                            last_active=self.old, disconnected_at=disconnected_at)
        self.sup._workers["c1"] = state
        return state, proc, conn

    def test_online_idle_worker_receives_shutdown_and_is_terminated(self):
        state, proc, conn = self._attach()
        asyncio.run(self.sup._check_workers())

        self.assertIn("c1", self.sup._expected_exit)
        self.assertTrue(any(f.get("op") == "worker.shutdown" for f in conn.sent),
                        "在线 worker 必须收到 shutdown 帧才能干净退出")
        self.assertTrue(proc.terminated, "空闲 worker 的进程应被回收")

    def test_busy_worker_is_not_reclaimed(self):
        _, proc, conn = self._attach(busy=True)
        asyncio.run(self.sup._check_workers())
        self.assertNotIn("c1", self.sup._expected_exit)
        self.assertFalse(conn.sent)
        self.assertFalse(proc.terminated)

    def test_recently_active_worker_is_not_reclaimed(self):
        state, proc, conn = self._attach()
        state.last_active = time.time()
        asyncio.run(self.sup._check_workers())
        self.assertNotIn("c1", self.sup._expected_exit)
        self.assertFalse(conn.sent)
        self.assertFalse(proc.terminated)

    def test_disconnected_idle_worker_is_still_terminated(self):
        # conn 缺失时 shutdown 发不出去，但仍应走 _terminate，不能留孤儿进程
        state, proc, _ = self._attach(conn=None, disconnected_at=None)
        asyncio.run(self.sup._check_workers())
        self.assertTrue(proc.terminated)


if __name__ == "__main__":
    unittest.main()
