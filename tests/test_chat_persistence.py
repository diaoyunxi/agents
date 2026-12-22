#!/usr/bin/env python3
"""会话文件落盘回归测试：确保「前端已显示的文本」不会只停留在事件流里。

覆盖：流式 delta 中途停止、子进程崩溃 flush、断点续跑不重复、连续崩溃放弃、
主进程意外退出后残留补写、SSE 不落盘、检查点损坏容错。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import conversation_store
import ws_server
from chat_persistence import ChatCollector, clear_pending, pending_path


class FakeRegistry:
    def __init__(self) -> None:
        self.broadcasts: list[dict] = []

    async def broadcast(self, event: dict, conversation_id: str = "") -> None:
        self.broadcasts.append(event)


class FakeSupervisor:
    async def run(self, cid: str, payload: dict, session: str) -> bool:
        return True

    async def stop(self, cid: str) -> bool:
        return True


class _IsolatedCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        self.patches = [
            mock.patch.object(conversation_store, "CHAT_DIR", self.root / "chat"),
            mock.patch.object(ws_server, "BASE_DIR", self.root),
            mock.patch("config.CONFIG_PATH", self.root / "config.json"),
            mock.patch("config._cache", {}),
            mock.patch("config._cache_mtime", 0.0),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._stop_patches)

    def _stop_patches(self) -> None:
        for p in getattr(self, "patches", []):
            p.stop()

    async def _run_scenario(self, name: str, frames: list[tuple], persist: bool = True):
        cid = "case_" + name
        tm = ws_server.ChatTaskManager(FakeRegistry(), FakeSupervisor())
        await tm.start(cid, "用户问题", [], persist=persist)
        for kind, payload in frames:
            await tm.on_worker_frame(cid, kind, payload)
        task = tm._tasks.get(cid)
        if task is not None:
            await asyncio.wait_for(task, timeout=5)
        conv = conversation_store.get(cid)
        return cid, conv, pending_path(self.root, cid)


class DropRegressionTests(_IsolatedCase):
    async def test_delta_only_then_stop_is_persisted(self) -> None:
        """回归：/stop 发生在流式输出中途，前端已看到 delta，文件里却只有 user。"""
        _, conv, checkpoint = await self._run_scenario("stop_after_delta", [
            ("event", {"event": "delta", "content": "你好，这是流式的一半"}),
            ("event", {"event": "delta", "content": "后半段文本"}),
            ("finished", {"reason": "cancelled"}),
        ])
        msgs = conv["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertIn("你好，这是流式的一半后半段文本", msgs[1]["content"])
        self.assertIn("任务已停止", msgs[1]["content"])
        self.assertFalse(checkpoint.exists(), "正常结束后检查点必须删除")

    async def test_crash_flush_persists_segment_before_resume(self) -> None:
        """回归：supervisor 的 flush 帧原先被 _run 忽略，崩溃前内容不落盘。"""
        _, conv, checkpoint = await self._run_scenario("crash_flush", [
            ("event", {"event": "delta", "content": "崩溃前已推给前端"}),
            ("flush", {"reason": "worker_crashed"}),
            ("event", {"event": "delta", "content": "续跑后的新内容"}),
            ("event", {"event": "message", "raw": "续跑后的新内容"}),
            ("finished", {"reason": "completed"}),
        ])
        msgs = conv["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "assistant"])
        self.assertIn("崩溃前已推给前端", msgs[1]["content"])
        self.assertIn("已自动重拉", msgs[1]["content"])
        # 续跑段落独立，不能把崩溃前的文本再累加一次
        self.assertEqual(msgs[2]["content"], "续跑后的新内容")
        self.assertFalse(checkpoint.exists())

    async def test_message_raw_replaces_delta_without_duplication(self) -> None:
        _, conv, _ = await self._run_scenario("normal", [
            ("event", {"event": "delta", "content": "完整"}),
            ("event", {"event": "delta", "content": "回复"}),
            ("event", {"event": "message", "raw": "完整回复"}),
            ("finished", {"reason": "completed"}),
        ])
        self.assertEqual(conv["messages"][1]["content"], "完整回复")

    async def test_restart_limit_persists_error_notice(self) -> None:
        _, conv, _ = await self._run_scenario("abandoned", [
            ("event", {"event": "delta", "content": "最后一段输出"}),
            ("event", {"event": "error", "message": "连续崩溃，已停止自动重拉"}),
            ("finished", {"reason": "worker_crashed"}),
        ])
        content = conv["messages"][1]["content"]
        self.assertIn("最后一段输出", content)
        self.assertIn("连续崩溃，已停止自动重拉", content)
        self.assertIn("已停止自动重拉", content)

    async def test_local_error_event_is_persisted(self) -> None:
        """_run 自己广播的 error 文本原先绕过了收集器，只出现在前端。"""
        _, conv, _ = await self._run_scenario("local_error", [
            ("finished", {"reason": "busy"}),
        ])
        msgs = conv["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertIn("agent 子进程结束: busy", msgs[1]["content"])

    async def test_main_process_crash_leftover_is_recovered_on_next_message(self) -> None:
        """主进程在生成中途退出：下次同会话新消息时先补写残留 assistant。"""
        cid = "case_recover"
        checkpoint = pending_path(self.root, cid)
        collector = ChatCollector()
        collector.collect({"event": "delta", "content": "主进程挂掉前已显示"})
        collector.collect({"event": "tool_end", "tool": "x", "output": "ok",
                           "ok": True, "tool_call_id": "call_1"})
        collector.persist(checkpoint)

        tm = ws_server.ChatTaskManager(FakeRegistry(), FakeSupervisor())
        await tm.start(cid, "新问题", [])
        await tm.on_worker_frame(cid, "event", {"event": "message", "raw": "新回复"})
        await tm.on_worker_frame(cid, "finished", {"reason": "completed"})
        await asyncio.wait_for(tm._tasks[cid], timeout=5)

        conv = conversation_store.get(cid)
        self.assertEqual([m["role"] for m in conv["messages"]],
                         ["assistant", "user", "assistant"])
        self.assertIn("主进程挂掉前已显示", conv["messages"][0]["content"])
        self.assertIn("服务在生成过程中意外退出", conv["messages"][0]["content"])
        self.assertEqual(conv["messages"][0]["tool_results"][0]["output"], "ok")
        self.assertFalse(checkpoint.exists())

    async def test_corrupt_checkpoint_is_discarded_without_breaking_chat(self) -> None:
        cid = "case_corrupt"
        checkpoint = pending_path(self.root, cid)
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        checkpoint.write_text("{not json", encoding="utf-8")
        tm = ws_server.ChatTaskManager(FakeRegistry(), FakeSupervisor())
        await tm.start(cid, "问题", [])
        await tm.on_worker_frame(cid, "finished", {"reason": "completed"})
        await asyncio.wait_for(tm._tasks[cid], timeout=5)
        conv = conversation_store.get(cid)
        self.assertEqual([m["role"] for m in conv["messages"]], ["user"])
        self.assertFalse(checkpoint.exists())

    async def test_sse_mode_does_not_persist_or_create_checkpoint(self) -> None:
        _, conv, checkpoint = await self._run_scenario("sse", [
            ("event", {"event": "delta", "content": "SSE 流"}),
            ("finished", {"reason": "completed"}),
        ], persist=False)
        self.assertIsNone(conv, "SSE 镜像不应创建会话文件")
        self.assertFalse(checkpoint.exists())


class CollectorUnitTests(unittest.TestCase):
    def test_tool_end_without_start_gets_paired_call(self) -> None:
        c = ChatCollector()
        c.collect({"event": "tool_end", "tool": "run", "arguments": {},
                   "tool_call_id": "c1", "output": "done", "ok": True})
        msg = c.build_message()
        self.assertEqual(len(msg["tool_calls"]), 1)
        self.assertEqual(msg["tool_results"][0]["output"], "done")

    def test_empty_collector_has_no_content(self) -> None:
        c = ChatCollector()
        c.collect({"event": "round", "index": 1})
        self.assertFalse(c.has_content())

    def test_roundtrip_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "pending.json"
            c = ChatCollector()
            c.collect({"event": "delta", "content": "半截"})
            c.collect({"event": "message", "raw": "完整"})
            c.persist(path)
            restored = ChatCollector.restore(path)
            self.assertIsNotNone(restored)
            self.assertEqual(restored.build_message()["content"], "完整")
            c.reset()
            self.assertFalse(c.has_content())
            clear_pending(path)
            self.assertFalse(path.exists())

    def test_wrong_version_checkpoint_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "pending.json"
            path.write_text(json.dumps({"version": -1, "stream_parts": ["x"]}),
                            encoding="utf-8")
            self.assertIsNone(ChatCollector.restore(path))
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
