#!/usr/bin/env python3
"""带 conversation_id 的事件只能投递给订阅该会话的连接。"""

from __future__ import annotations

import asyncio
import unittest

import ws_server


class _WS:
    def __init__(self) -> None:
        self.frames: list[str] = []

    async def send_text(self, frame: str) -> None:
        self.frames.append(frame)


class ConversationIsolationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ws_server.ConnectionRegistry()
        self.a_ws, self.b_ws = _WS(), _WS()
        self.conn_a = ws_server.Connection(self.a_ws, authenticated=True,
                                           subscriptions={"cid-a"})
        self.conn_b = ws_server.Connection(self.b_ws, authenticated=True,
                                           subscriptions={"cid-b"})
        asyncio.run(self.registry.add(self.conn_a))
        asyncio.run(self.registry.add(self.conn_b))

    def test_session_event_only_to_subscriber(self) -> None:
        asyncio.run(self.registry.broadcast(
            {"event": "tool_end", "output": "private content"}, "cid-a"))
        self.assertEqual(len(self.a_ws.frames), 1)
        self.assertIn("private content", self.a_ws.frames[0])
        self.assertEqual(self.b_ws.frames, [])

    def test_global_event_to_all(self) -> None:
        asyncio.run(self.registry.broadcast({"op": "config.changed"}))
        self.assertEqual(len(self.a_ws.frames), 1)
        self.assertEqual(len(self.b_ws.frames), 1)

    def test_send_to_conversation_respects_subscription(self) -> None:
        asyncio.run(self.registry._send_to_conversation("cid-b", "frame-b"))
        self.assertEqual(self.a_ws.frames, [])
        self.assertEqual(self.b_ws.frames, ["frame-b"])

    def test_attach_subscribes_connection(self) -> None:
        conn = ws_server.Connection(_WS(), authenticated=True)
        asyncio.run(self.registry.add(conn))
        dispatcher = ws_server.OperationDispatcher(
            self.registry, ws_server.ChatTaskManager(self.registry))
        dispatcher._HANDLERS = dispatcher._build_handlers()
        asyncio.run(dispatcher.dispatch(conn, "chat.attach", {"conversation_id": "cid-a"}, "m1"))
        self.assertIn("cid-a", conn.subscriptions)

    def test_auto_created_conversation_subscribed_before_start(self) -> None:
        ws = _WS()
        conn = ws_server.Connection(ws, authenticated=True)
        asyncio.run(self.registry.add(conn))

        class FakeTM:
            def __init__(self, registry):
                self.registry = registry

            async def start(self, conversation_id, *args, **kwargs):
                await self.registry.broadcast(
                    {"event": "chat.start", "conversation_id": conversation_id}, conversation_id)
                return "s1"

            def is_running(self, cid):
                return False

        dispatcher = ws_server.OperationDispatcher(self.registry, FakeTM(self.registry))
        dispatcher._HANDLERS = dispatcher._build_handlers()
        asyncio.run(dispatcher.dispatch(conn, "chat.send", {"message": "hello"}, "m2"))
        self.assertTrue(any("chat.start" in f for f in ws.frames))
        self.assertEqual(len(conn.subscriptions), 1)


if __name__ == "__main__":
    unittest.main()
