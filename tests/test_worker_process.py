#!/usr/bin/env python3
"""每对话子进程架构的回归测试。

覆盖：状态快照、崩溃重拉退避与上限、答案转发、run_chat 的断点续跑，
以及「真起 uvicorn + 真 fork worker + 子进程硬崩溃 + 自动重拉续跑」端到端。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

import config
import worker_supervisor as wsup
from worker_state import SNAPSHOT_VERSION, ResumeHook, snapshot_path

BASE_DIR = Path(__file__).resolve().parent.parent


class ResumeHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "snap.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_checkpoint_then_resume(self) -> None:
        hook = ResumeHook(self.path, "sess-1")
        state = {"round_index": 3, "messages": [{"role": "system", "content": "x"}]}
        hook.checkpoint(state)
        got = hook.resume()
        self.assertEqual(got["round_index"], 3)
        self.assertEqual(got["messages"], state["messages"])
        self.assertEqual(got["run_id"], "sess-1")
        self.assertEqual(ResumeHook.read_run_id(self.path), "sess-1")

    def test_run_id_mismatch_discards_old_snapshot(self) -> None:
        ResumeHook(self.path, "old").checkpoint(
            {"round_index": 2, "messages": [{"role": "user", "content": "x"}]})
        self.assertIsNone(ResumeHook(self.path, "new").resume())
        self.assertFalse(self.path.exists())

    def test_corrupt_or_wrong_version_is_ignored(self) -> None:
        self.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(ResumeHook(self.path, "s").resume())
        self.path.write_text(json.dumps({"version": -1, "run_id": "s", "messages": [1]}),
                             encoding="utf-8")
        self.assertIsNone(ResumeHook(self.path, "s").resume())
        self.assertFalse(self.path.exists())

    def test_snapshot_without_messages_is_rejected(self) -> None:
        hook = ResumeHook(self.path, "s")
        hook.checkpoint({"round_index": 1, "messages": []})
        self.assertIsNone(ResumeHook(self.path, "s").resume())

    def test_clear_and_version(self) -> None:
        hook = ResumeHook(self.path, "s")
        hook.checkpoint({"round_index": 1, "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(json.loads(self.path.read_text())["version"], SNAPSHOT_VERSION)
        hook.clear()
        self.assertFalse(self.path.exists())

    def test_safe_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(snapshot_path(Path(td), "../evil").name, "___evil.json")


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.frames: list[tuple[str, str, dict]] = []

        async def on_frame(cid: str, kind: str, payload: dict) -> None:
            self.frames.append((cid, kind, payload))

        self.sup = wsup.WorkerSupervisor(BASE_DIR, on_frame, "127.0.0.1", 6573, "tok")
        # 退避基数压到毫秒级，避免测试真的等 1+2+4+8+16 秒
        self.cfg_patch = mock.patch.object(
            config, "get",
            side_effect=lambda path, default=None: (
                {"worker.idle_ttl": 600, "worker.max_restarts": 5,
                 "worker.restart_backoff": 0.01, "worker.restart_cap": 0.16}.get(path, default)))
        self.cfg_patch.start()
        self.spawn_patch = mock.patch.object(self.sup, "_spawn", new=mock.AsyncMock())
        self.spawn_patch.start()

    async def asyncTearDown(self) -> None:
        self.spawn_patch.stop()
        self.cfg_patch.stop()

    async def test_exponential_backoff_and_restart_limit(self) -> None:
        cid = "c1"
        self.sup._workers[cid] = wsup.WorkerState(cid=cid, session="sess")
        for _ in range(6):
            await self.sup._handle_crash(cid, 7)
        restarts = [p for _, kind, p in self.frames
                    if kind == "event" and p.get("event") == "worker.restarted"]
        self.assertEqual([p["attempt"] for p in restarts], [1, 2, 3, 4, 5])
        self.assertEqual([p["retry_in"] for p in restarts], [0.01, 0.02, 0.04, 0.08, 0.16])
        self.assertEqual(self.sup._spawn.await_count, 5)
        endings = [p for _, kind, p in self.frames if kind == "finished"]
        self.assertEqual(len(endings), 1)
        self.assertEqual(endings[0]["reason"], "worker_crashed")

    async def test_completed_run_resets_crash_counter(self) -> None:
        cid = "c2"
        self.sup._workers[cid] = wsup.WorkerState(cid=cid, session="sess", busy=True)
        self.sup._crash_counts[cid] = 3
        await self.sup._on_worker_frame(cid, {"op": "worker.finished",
                                              "reason": "completed", "session_id": "sess"})
        self.assertNotIn(cid, self.sup.restart_counts())
        self.assertFalse(self.sup._workers[cid].busy)

    async def test_answer_routed_by_pending_question(self) -> None:
        cid = "c3"
        self.sup._workers[cid] = wsup.WorkerState(
            cid=cid, session="sess", pending=[{"id": "q_1", "question": "?"}])
        sent: list[dict] = []

        async def fake_send(c: str, frame: dict) -> bool:
            sent.append(frame)
            return True

        with mock.patch.object(self.sup, "_send", new=fake_send):
            self.assertTrue(await self.sup.answer("q_1", "yes"))
            self.assertFalse(await self.sup.answer("q_missing", "no"))
        self.assertEqual(sent[0]["op"], "worker.answer")
        self.assertEqual(sent[0]["qid"], "q_1")

    async def test_pending_questions_carry_conversation_id(self) -> None:
        self.sup._workers["a"] = wsup.WorkerState(cid="a", pending=[{"id": "q_a"}])
        self.sup._workers["b"] = wsup.WorkerState(cid="b", pending=[{"id": "q_b"}])
        pending = await self.sup.pending_questions()
        self.assertEqual({p["conversation_id"] for p in pending}, {"a", "b"})

    async def test_internal_auth_rejects_bad_token(self) -> None:
        class FakeWS:
            def __init__(self) -> None:
                self.closed = None
                self.sent: list[str] = []

            async def accept(self) -> None:
                return None

            async def iter_text(self):
                yield json.dumps({"op": "internal.auth", "token": "wrong", "cid": "c"})

            async def send_text(self, text: str) -> None:
                self.sent.append(text)

            async def close(self, code: int = 1000, reason: str = "") -> None:
                self.closed = (code, reason)

        ws = FakeWS()
        await self.sup.serve_connection(ws)  # type: ignore[arg-type]
        self.assertEqual(ws.closed[0], 1008)
        self.assertEqual(self.sup.worker_count(), 0)


class RuntimeResumeTests(unittest.IsolatedAsyncioTestCase):
    """验证 agent_runtime.run_chat(hook=...) 从快照断点续跑。"""

    def _snapshot(self, round_index: int = 2) -> dict:
        return {
            "version": SNAPSHOT_VERSION, "run_id": "sess", "saved_at": time.time(),
            "round_index": round_index,
            "messages": [{"role": "system", "content": "sys"},
                         {"role": "user", "content": "hello"}],
            "total_calls": 0, "idle_streak": 0, "parse_streak": 0,
            "chosen_model": "m", "model_type": "text_generation",
            "provider_id": "p", "model": "m", "user_input": "hello",
            "workspace": "", "mode": "", "skill_names": [],
            "selected_skills": [], "skill_note": "", "system": "sys",
            "limits": {"enabled": True, "max_rounds": 25,
                       "max_total_calls": 60, "max_calls_per_round": 10},
            "started": time.time(), "tools": [], "enabled_tool_names": [],
            "dynamic_tool_names": [], "history_tool_names": [], "changes": [],
        }

    async def _run_with(self, resume: dict | None) -> tuple[list[dict], Any]:
        import agent_runtime

        class FakeHook:
            def __init__(self, snap: dict | None) -> None:
                self.snap = snap
                self.states: list[dict] = []
                self.cleared = False

            def resume(self) -> dict | None:
                return self.snap

            def checkpoint(self, state: dict) -> None:
                self.states.append(state)

            def clear(self) -> None:
                self.cleared = True

        async def fake_stream(provider, model_id, messages, tools=None):
            yield {"type": "content_delta", "content": "hi"}

        hook = FakeHook(resume)
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps({"ai": {"use_function_calling": False}}),
                                encoding="utf-8")
            with mock.patch.object(config, "CONFIG_PATH", cfg_path), \
                    mock.patch.object(config, "_cache", {}), \
                    mock.patch.object(config, "_cache_mtime", 0.0), \
                    mock.patch.object(agent_runtime, "resolve_provider",
                                      return_value=({"id": "p", "name": "P"}, "m")), \
                    mock.patch.object(agent_runtime.ai_client, "model_type_of",
                                      return_value="text_generation"), \
                    mock.patch.object(agent_runtime.ai_client, "fallback_model_candidates",
                                      return_value=[]), \
                    mock.patch.object(agent_runtime.ai_client, "stream_chat", new=fake_stream), \
                    mock.patch.object(agent_runtime.prompt_builder, "build_system_prompt",
                                      return_value="sys"), \
                    mock.patch.object(agent_runtime.prompt_builder, "build_user_context",
                                      return_value="ctx"), \
                    mock.patch.object(agent_runtime.tool_loader, "list_enabled_tools",
                                      return_value=[]), \
                    mock.patch.object(agent_runtime.mcp_manager, "refresh_prompt",
                                      new=mock.AsyncMock()), \
                    mock.patch.object(agent_runtime.interaction, "cancel_all"):
                events = [ev async for ev in agent_runtime.run_chat(
                    "hello", [], skill_names=[], hook=hook)]
        return events, hook

    async def test_resume_skips_start_and_continues_at_saved_round(self) -> None:
        snap = self._snapshot(round_index=2)
        events, hook = await self._run_with(snap)
        kinds = [e.get("event") for e in events]
        self.assertNotIn("start", kinds)
        self.assertEqual(next(e["index"] for e in events if e.get("event") == "round"), 2)
        self.assertIn("end", kinds)
        self.assertTrue(hook.states)
        self.assertEqual(hook.states[0]["round_index"], 2)
        self.assertEqual(hook.states[0]["messages"], snap["messages"])
        self.assertTrue(hook.cleared)

    async def test_fresh_run_writes_checkpoint_at_round_one(self) -> None:
        events, hook = await self._run_with(None)
        self.assertIn("start", [e.get("event") for e in events])
        self.assertEqual(hook.states[0]["round_index"], 1)
        self.assertTrue(hook.cleared)


class WorkerEndToEndTests(unittest.IsolatedAsyncioTestCase):
    """真起 uvicorn + 真 fork worker，验证硬崩溃后自动重拉并从快照续跑。"""

    async def asyncSetUp(self) -> None:
        import uvicorn

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        # 仓库基线测试会在 setUp 抛错且不执行 tearDown，可能把 config.CONFIG_PATH
        # 泄漏成已失效的临时路径。这里全程显式隔离配置，不依赖任何全局残留。
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self._cfg_patches = [
            mock.patch.object(config, "CONFIG_PATH", root / "config.json"),
            mock.patch.object(config, "BACKUP_DIR", root / "backups"),
            mock.patch.object(config, "_cache", {}),
            mock.patch.object(config, "_cache_mtime", 0.0),
            mock.patch.object(config, "start_watcher", return_value=None),
        ]
        for p in self._cfg_patches:
            p.start()
        self.addCleanup(self._stop_cfg_patches)
        cfg = {
            "server": {"host": "127.0.0.1", "port": self.port, "workspace": "."},
            "auth": {"enabled": True, "username": "admin",
                     "password": "integration-pw", "setup_done": True},
            "worker": {"idle_ttl": 600, "max_restarts": 5,
                       "restart_backoff": 0.05, "restart_cap": 1.0},
            "ai": {"use_function_calling": False},
        }
        (root / "config.json").write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        config.load(force=True)

        self.backups: dict[str, bytes | None] = {}
        for name in (".daemon_token",):
            path = BASE_DIR / name
            self.backups[name] = path.read_bytes() if path.exists() else None
        self.env_backup = {k: os.environ.get(k) for k in
                           ("AGENTS_WORKER_FAKE_RUNTIME", "AGENTS_WORKER_CRASH_AFTER")}
        os.environ["AGENTS_WORKER_FAKE_RUNTIME"] = "1"
        os.environ["AGENTS_WORKER_CRASH_AFTER"] = "3"

        class _Server(uvicorn.Server):
            def install_signal_handlers(self) -> None:
                return None

        self.server = _Server(uvicorn.Config("app:app", host="127.0.0.1",
                                             port=self.port, reload=False,
                                             log_level="warning"))
        self.thread = threading.Thread(target=self.server.run, name="test-uvicorn",
                                       daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/api/health", timeout=0.5) as resp:
                    if resp.status == 200:
                        break
            except OSError:
                await asyncio.sleep(0.1)
        else:
            self.fail("测试服务未在 20 秒内就绪")
        self.cid = ""
        self.ws = None

    def _stop_cfg_patches(self) -> None:
        for p in getattr(self, "_cfg_patches", []):
            p.stop()

    async def asyncTearDown(self) -> None:
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:  # noqa: S110  # 测试收尾，关闭失败不影响断言
                pass
        self.server.should_exit = True
        self.thread.join(timeout=10)
        if self.cid:
            import conversation_store
            conversation_store.delete(self.cid)
            for rel in (".worker_state", "worker_logs"):
                for suffix in (".json", ".pending.json", ".log"):
                    (BASE_DIR / rel / (wsup._safe(self.cid) + suffix)).unlink(missing_ok=True)
        for name, data in self.backups.items():
            path = BASE_DIR / name
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        for key, value in self.env_backup.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    async def test_crash_restart_and_resume(self) -> None:
        import websockets

        import daemon

        token = daemon.ensure_token()
        self.ws = await websockets.connect(f"ws://127.0.0.1:{self.port}/ws")
        await self.ws.send(json.dumps({"op": "auth", "msg_id": "auth", "token": token}))
        auth_reply = json.loads(await asyncio.wait_for(self.ws.recv(), timeout=5))
        self.assertTrue(auth_reply.get("ok"), auth_reply)

        await self.ws.send(json.dumps({
            "op": "chat.send", "msg_id": "send",
            "data": {"message": "请验证子进程崩溃续跑"},
        }))
        events: list[dict] = []
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=2)
            except asyncio.TimeoutError:
                continue
            frame = json.loads(raw)
            if frame.get("op") == "ack" and frame.get("msg_id") == "send":
                self.cid = str((frame.get("data") or {}).get("conversation_id") or "")
            if "event" in frame:
                events.append(frame)
                if frame.get("event") == "end":
                    break
        # end 事件先于 worker.finished，给会话落盘消费者一点收尾时间
        await asyncio.sleep(1.0)
        print("[e2e] events:", [e.get("event") for e in events])
        self.assertTrue(self.cid, "未拿到 conversation_id")
        self.assertTrue(any(e.get("event") == "worker.restarted" for e in events),
                        "未观察到崩溃重拉事件")
        self.assertTrue(any(e.get("event") == "end" for e in events),
                        "续跑后未收到结束事件")

        import conversation_store
        conv = conversation_store.get(self.cid)
        self.assertIsNotNone(conv, "会话未落盘")
        roles = [m.get("role") for m in (conv or {}).get("messages", [])]
        self.assertIn("user", roles)
        self.assertIn("assistant", roles)


if __name__ == "__main__":
    unittest.main()
