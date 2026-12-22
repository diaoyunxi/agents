#!/usr/bin/env python3
"""代码式上下文压缩的回归测试：触发判断、三种手段、配对完整性与 run_chat 接入。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

import config
import context_compressor as cc

BIG = "X" * 6000
LISTING = "当前工作区根目录内容：\n" + "\n".join(f"file_{i}.txt" for i in range(60))
SYSTEM = "# 核心规则\n请调用工具完成任务。\n\n" + LISTING
IDLE = ("（运行时提醒）你这一轮没有调用任何工具，任务尚未被标记为结束。\n"
        "请继续推进：如果确实已经完成，请调用工具 `stop` 来显式结束。")
RESULT_BLOCK = ("[工具执行结果]\n- 工具 `read_file`：成功\n  参数: {\"path\": \"a.txt\"}\n"
                "  输出: " + BIG + "\n请根据以上结果决定下一步（继续调用工具，或给出最终答复）。")


def _messages() -> list[dict]:
    """构造 3 轮工具调用历史：前 2 轮已消费，最后 1 轮保留全文。"""
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "读取并处理文件"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": BIG},
        {"role": "assistant", "content": "已读取"},
        {"role": "user", "content": IDLE},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c2", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\":\"b.txt\"}"}}]},
        {"role": "tool", "tool_call_id": "c2", "content": BIG},  # 与 c1 输出重复
        {"role": "assistant", "content": "已读取"},
        {"role": "user", "content": RESULT_BLOCK},
        {"role": "assistant", "content": "处理完成"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c3", "type": "function",
             "function": {"name": "write_to_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c3", "content": "写入成功"},
        {"role": "user", "content": "请总结"},
    ]


def _ids_paired(messages: list[dict]) -> bool:
    """每个 assistant.tool_calls 的 id 都必须有对应 role=tool 消息（API 配对约束）。"""
    tool_ids = {str(m.get("tool_call_id")) for m in messages
                if isinstance(m, dict) and m.get("role") == "tool"}
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for call in m.get("tool_calls") or []:
            if str(call.get("id")) not in tool_ids:
                return False
    return True


class EstimateTests(unittest.TestCase):
    def test_multimodal_content_is_counted_and_not_lost(self) -> None:
        msgs = [{"role": "tool", "content": [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 1000}},
        ]}]
        self.assertGreater(cc.estimate_chars(msgs), 1000)
        self.assertIn("data:image/png;base64,", cc._content_text(msgs[0]))
        self.assertEqual(cc.estimate_tokens(msgs), cc.estimate_chars(msgs) // 4)

    def test_trigger_by_ratio_and_by_chars(self) -> None:
        msgs = [{"role": "user", "content": "A" * 4000}]  # 约 1000 token
        hit, info = cc.should_compress(msgs, {"context_window": 1000,
                                              "trigger_ratio": 0.8, "trigger_chars": 0})
        self.assertTrue(hit)
        self.assertEqual(info["triggered_by"], "ratio")
        hit, info = cc.should_compress(msgs, {"context_window": 1000000,
                                              "trigger_ratio": 0, "trigger_chars": 3000})
        self.assertTrue(hit)
        self.assertEqual(info["triggered_by"], "chars")

    def test_no_trigger_below_threshold_or_disabled(self) -> None:
        msgs = [{"role": "user", "content": "hi"}]
        hit, _ = cc.should_compress(msgs, {"context_window": 100000,
                                           "trigger_ratio": 0.8, "trigger_chars": 0})
        self.assertFalse(hit)
        hit, _ = cc.should_compress(msgs, {"enabled": False, "trigger_chars": 1})
        self.assertFalse(hit)


class CompressTests(unittest.TestCase):
    CFG: ClassVar[dict] = {"enabled": True, "context_window": 10, "trigger_ratio": 0.01,
           "trigger_chars": 0, "keep_recent_tool_rounds": 1,
           "max_output_chars": 100, "dedupe": True, "min_gain_ratio": 0.0}

    def test_drops_consumed_tool_results_but_keeps_pairing(self) -> None:
        msgs = _messages()
        out, stats = cc.compress(msgs, self.CFG)
        self.assertTrue(stats["applied"])
        self.assertGreaterEqual(stats["tool_results_dropped"], 2)
        self.assertTrue(_ids_paired(out), "压缩破坏了 tool_call_id 配对")
        dropped = [m for m in out if m.get("role") == "tool"
                   and m.get("content") == cc.TOOL_PLACEHOLDER]
        self.assertTrue(dropped)
        self.assertTrue(all("tool_call_id" in m for m in dropped))
        # 最近一轮（c3）保留全文
        last = [m for m in out if m.get("role") == "tool" and m.get("tool_call_id") == "c3"]
        self.assertEqual(len(last), 1)
        self.assertEqual(last[0]["content"], "写入成功")

    def test_strips_fixed_templates(self) -> None:
        msgs = _messages()
        out, stats = cc.compress(msgs, self.CFG)
        self.assertGreater(stats["templates_removed"], 0)
        text = "\n".join(cc._content_text(m) for m in out)
        self.assertNotIn("（运行时提醒）", text)            # idle 续推模板
        self.assertNotIn("请根据以上结果决定下一步", text)  # 结果块包装行
        self.assertNotIn("当前工作区根目录内容", text)      # system 目录清单
        self.assertIn(cc.CONTEXT_PLACEHOLDER, text)

    def test_dedupe_folds_duplicates_and_never_removes_current_input(self) -> None:
        msgs = _messages()
        out, stats = cc.compress(msgs, self.CFG)
        self.assertGreater(stats["duplicates_folded"], 0)
        self.assertEqual(out[-1], {"role": "user", "content": "请总结"})
        # 重复的 "已读取" assistant 被折叠成一条
        self.assertEqual(sum(1 for m in out if m.get("content") == "已读取"), 1)
        # 带 tool_calls 的 assistant 一条都不能删
        self.assertEqual(sum(1 for m in out if m.get("role") == "assistant" and m.get("tool_calls")), 3)
        self.assertTrue(_ids_paired(out))

    def test_multimodal_base64_is_stripped(self) -> None:
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "看图"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": [
                {"type": "text", "text": "图片内容"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 20000}},
            ]},
            {"role": "user", "content": "继续"},
        ]
        out, _ = cc.compress(msgs, self.CFG)
        text = "\n".join(cc._content_text(m) for m in out)
        self.assertNotIn("base64,", text)
        self.assertIn(cc.IMAGE_PLACEHOLDER, text)
        self.assertTrue(_ids_paired(out))

    def test_small_gain_does_not_rewrite(self) -> None:
        msgs = [{"role": "system", "content": "S" * 10000},
                {"role": "user", "content": "hi"}]
        cfg = dict(self.CFG, min_gain_ratio=0.9)
        out, stats = cc.compress(msgs, cfg)
        self.assertFalse(stats["applied"])
        self.assertEqual(stats["reason"], "gain_too_small")
        self.assertEqual(out, msgs)

    def test_maybe_compress_replaces_in_place(self) -> None:
        msgs = _messages()
        original = msgs
        stats = cc.maybe_compress(msgs, self.CFG)
        self.assertTrue(stats["applied"])
        self.assertIs(msgs, original, "必须原地替换，run_chat 的闭包引用同一对象")
        self.assertTrue(any(m.get("content") == cc.TOOL_PLACEHOLDER for m in msgs))
        self.assertTrue(_ids_paired(msgs))

    def test_dedupe_can_be_disabled(self) -> None:
        msgs = _messages()
        cfg = dict(self.CFG, dedupe=False)
        out, stats = cc.compress(msgs, cfg)
        self.assertEqual(stats["duplicates_folded"], 0)
        self.assertEqual(sum(1 for m in out if m.get("content") == "已读取"), 2)


class RunChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """压缩接入 run_chat：请求前裁剪、快照写压缩后的上下文、不额外调模型。"""

    async def test_compression_applied_before_request_and_snapshot(self) -> None:
        import agent_runtime

        class FakeHook:
            def __init__(self) -> None:
                self.states: list[dict] = []
                self.cleared = False

            def resume(self):
                return None

            def checkpoint(self, state: dict) -> None:
                self.states.append(state)

            def clear(self) -> None:
                self.cleared = True

        async def fake_stream(provider, model_id, messages, tools=None):
            seen.append([dict(m) for m in messages])
            yield {"type": "content_delta", "content": "ok"}

        seen: list[list[dict]] = []
        hook = FakeHook()
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(json.dumps({
                "ai": {"use_function_calling": False},
                "compression": {"enabled": True, "context_window": 10,
                                "trigger_ratio": 0.01, "trigger_chars": 0,
                                "keep_recent_tool_rounds": 1,
                                "max_output_chars": 100, "dedupe": True,
                                "min_gain_ratio": 0.0},
            }), encoding="utf-8")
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
                                      return_value=LISTING), \
                    mock.patch.object(agent_runtime.tool_loader, "list_enabled_tools",
                                      return_value=[]), \
                    mock.patch.object(agent_runtime, "build_messages_from_history",
                                      return_value=_messages()[1:-1]), \
                    mock.patch.object(agent_runtime.mcp_manager, "refresh_prompt",
                                      new=mock.AsyncMock()), \
                    mock.patch.object(agent_runtime.interaction, "cancel_all"):
                events = [ev async for ev in agent_runtime.run_chat(
                    "请总结", [], skill_names=[], hook=hook)]

        self.assertTrue(any(e.get("event") == "limit" and "上下文已自动压缩" in e.get("message", "")
                            for e in events), "未广播压缩提示")
        rounds = [e for e in events if e.get("event") == "round"]
        self.assertEqual(len(seen), len(rounds), "压缩不应触发额外的模型请求")
        sent = seen[0]
        self.assertTrue(_ids_paired(sent), "发给模型的 messages 配对被破坏")
        self.assertTrue(any(m.get("content") == cc.TOOL_PLACEHOLDER for m in sent),
                        "已消费的 tool result 未被压缩")
        self.assertTrue(hook.states, "未写快照")
        snapshot_messages = hook.states[0]["messages"]
        self.assertEqual(snapshot_messages, sent, "快照应保存压缩后的上下文")
        self.assertTrue(hook.states[0]["compression"]["applied"])


if __name__ == "__main__":
    unittest.main()
