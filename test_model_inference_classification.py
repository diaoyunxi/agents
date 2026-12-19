#!/usr/bin/env python3
"""model_inference 的 text_classification 分支不能因提示词花括号报错。"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import ai_client


class ClassificationInferenceTest(unittest.TestCase):
    def test_prompt_keeps_json_example_and_text(self) -> None:
        captured = {}

        # 用一个非常规分类值做响应：若解析被换成常量 fallback，断言会失败
        expected = {"label": "ham", "confidence": 0.42}
        async def fake_chat(provider, model, messages, tools=None):
            captured["messages"] = messages
            return '{"label": "ham", "confidence": 0.42}', "", None

        import asyncio
        with patch.object(ai_client, "chat", fake_chat):
            result = asyncio.run(ai_client.model_inference(
                {"id": "p", "base_url": "http://127.0.0.1:9/v1"}, "m1",
                "text_classification", {"text": "hello world"}))
        self.assertEqual(result["type"], "text_classification")
        self.assertEqual(result["result"]["classification"], expected)
        prompt = captured["messages"][0]["content"]
        self.assertIn('"label": ...', prompt)
        self.assertIn('"confidence": 0-1', prompt)
        self.assertTrue(prompt.endswith("hello world"))


if __name__ == "__main__":
    unittest.main()
