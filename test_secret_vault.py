#!/usr/bin/env python3
"""密钥栏回归测试：加密存放、整值替换、转义、脱敏、提示词与运行时接入。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config
import secret_vault
import ws_server

SECRET = "sk-test-9f8e7d6c5b4a3210"  # noqa: S105  # 测试用假密钥


class _IsolatedCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg_path = self.root / "config.json"
        self.cfg_path.write_text("{}", encoding="utf-8")
        self.patches = [
            mock.patch.object(config, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(config, "BACKUP_DIR", self.root / "backups"),
            mock.patch.object(config, "_cache", {}),
            mock.patch.object(config, "_cache_mtime", 0.0),
        ]
        for p in self.patches:
            p.start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        for p in getattr(self, "patches", []):
            p.stop()

    def set_vault(self, items: list[dict]) -> None:
        config.update(lambda cfg: cfg.update({"vault": items}))

    @staticmethod
    def entry(key: str, value: str, enabled: bool = True) -> dict:
        return {"id": "vault_" + key, "key": key, "enabled": enabled,
                **config.encrypt_secret(value)}


class CryptoTests(_IsolatedCase):
    def test_encrypt_decrypt_roundtrip(self) -> None:
        block = config.encrypt_secret(SECRET)
        self.assertNotIn(SECRET, json.dumps(block))
        self.assertIn("ciphertext", block)
        self.assertEqual(config.decrypt_secret(block), SECRET)

    def test_decrypt_corrupt_or_missing_returns_empty(self) -> None:
        self.assertEqual(config.decrypt_secret({}), "")
        self.assertEqual(config.decrypt_secret({"ciphertext": "!!!"}), "")

    def test_public_config_hides_ciphertext(self) -> None:
        self.set_vault([self.entry("GH_TOKEN", SECRET)])
        view = config.public_config()
        item = view["vault"][0]
        self.assertEqual(item["key"], "GH_TOKEN")
        self.assertTrue(item["has_value"])
        for key in ("enc_key", "iv", "ciphertext"):
            self.assertNotIn(key, item)
        self.assertNotIn(SECRET, json.dumps(view, ensure_ascii=False))


class ResolveTests(_IsolatedCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_vault([self.entry("GH_TOKEN", SECRET),
                        self.entry("OFF", "off-value", enabled=False)])

    def test_exact_whole_value_replacement(self) -> None:
        res = secret_vault.resolve_arguments({"token": "|GH_TOKEN|", "path": "a.txt"})
        self.assertEqual(res.resolved["token"], SECRET)
        self.assertEqual(res.display["token"], "|GH_TOKEN|")
        self.assertEqual(res.replaced, ["GH_TOKEN"])
        self.assertEqual(res.missing, [])

    def test_escaped_literal_is_not_recursively_replaced(self) -> None:
        res = secret_vault.resolve_arguments({"text": "\\|GH_TOKEN\\|"})
        self.assertEqual(res.resolved["text"], "|GH_TOKEN|")
        self.assertEqual(res.display["text"], "\\|GH_TOKEN\\|")
        self.assertEqual(res.replaced, [])

    def test_embedded_placeholder_is_not_replaced(self) -> None:
        res = secret_vault.resolve_arguments({"h": "Bearer |GH_TOKEN|", "note": "说明里提到 |GH_TOKEN| 这个标记"})
        self.assertEqual(res.resolved["h"], "Bearer |GH_TOKEN|")
        self.assertEqual(res.resolved["note"], "说明里提到 |GH_TOKEN| 这个标记")
        self.assertEqual(res.replaced, [])

    def test_nested_dict_and_list(self) -> None:
        res = secret_vault.resolve_arguments(
            {"items": [{"token": "|GH_TOKEN|"}, "plain"], "deep": {"x": ["|GH_TOKEN|"]}})
        self.assertEqual(res.resolved["items"][0]["token"], SECRET)
        self.assertEqual(res.resolved["deep"]["x"][0], SECRET)
        self.assertEqual(res.display["items"][0]["token"], "|GH_TOKEN|")
        self.assertEqual(res.replaced, ["GH_TOKEN"])

    def test_unknown_and_disabled_keys_are_reported(self) -> None:
        res = secret_vault.resolve_arguments({"a": "|NOPE|", "b": "|OFF|"})
        self.assertEqual(res.missing, ["NOPE", "OFF"])
        self.assertEqual(res.resolved["a"], "|NOPE|")
        msg = secret_vault.missing_message(res.missing)
        self.assertIn("|NOPE|", msg)
        self.assertIn("|GH_TOKEN|", msg)
        self.assertNotIn(SECRET, msg)

    def test_hot_reload_on_each_resolve(self) -> None:
        self.assertEqual(secret_vault.resolve_arguments({"a": "|GH_TOKEN|"}).resolved["a"], SECRET)
        self.set_vault([self.entry("GH_TOKEN", "new-value-long-enough")])
        self.assertEqual(secret_vault.resolve_arguments({"a": "|GH_TOKEN|"}).resolved["a"],
                         "new-value-long-enough")

    def test_mask_text_and_prompt_section(self) -> None:
        self.assertIn("|GH_TOKEN|", secret_vault.mask_text("输出里带 " + SECRET + " 结束"))
        self.assertNotIn(SECRET, secret_vault.mask_text("输出里带 " + SECRET + " 结束"))
        section = secret_vault.build_prompt_section()
        self.assertIn("|GH_TOKEN|", section)
        self.assertIn("\\|KEY\\|", section)
        self.assertNotIn(SECRET, section)
        self.assertNotIn("|OFF|", section)

    def test_enabled_keys_only(self) -> None:
        self.assertEqual(secret_vault.enabled_keys(), ["GH_TOKEN"])


class WsHandlerTests(_IsolatedCase):
    def _handlers(self) -> dict:
        return ws_server.OperationDispatcher(None, None)._build_handlers()

    def test_add_list_update_delete(self) -> None:
        h = self._handlers()
        added = h["vault.add"](None, {"key": "GH_TOKEN", "value": SECRET})["vault"]
        self.assertEqual(added["key"], "GH_TOKEN")
        self.assertTrue(added["has_value"])
        self.assertNotIn("ciphertext", added)
        self.assertEqual(secret_vault.secrets()["GH_TOKEN"], SECRET)

        listing = h["vault.list"](None, {})["vault"]
        self.assertEqual(len(listing), 1)
        self.assertNotIn(SECRET, json.dumps(listing, ensure_ascii=False))

        # 编辑时 value 留空 = 不改密文
        h["vault.update"](None, {"id": added["id"], "key": "TOKEN2"})
        self.assertEqual(secret_vault.secrets()["TOKEN2"], SECRET)
        h["vault.update"](None, {"id": added["id"], "enabled": False})
        self.assertEqual(secret_vault.enabled_keys(), [])
        h["vault.update"](None, {"id": added["id"], "value": "another-secret-value"})
        self.assertEqual(secret_vault.secrets(), {})  # 仍停用
        h["vault.update"](None, {"id": added["id"], "enabled": True})
        self.assertEqual(secret_vault.secrets()["TOKEN2"], "another-secret-value")

        h["vault.delete"](None, {"id": added["id"]})
        self.assertEqual(h["vault.list"](None, {})["vault"], [])

    def test_validation(self) -> None:
        h = self._handlers()
        for payload in ({"key": "", "value": "x"}, {"key": "a b", "value": "x"},
                        {"key": "OK", "value": ""}, {"key": "OK", "value": 123}):
            with self.assertRaises(ValueError):
                h["vault.add"](None, payload)
        h["vault.add"](None, {"key": "OK", "value": "value"})
        with self.assertRaises(ValueError):
            h["vault.add"](None, {"key": "ok", "value": "value"})  # 同名（忽略大小写）
        with self.assertRaises(ValueError):
            h["vault.delete"](None, {"id": "missing"})


class RunChatIntegrationTests(_IsolatedCase, unittest.IsolatedAsyncioTestCase):
    """真实值只进 _dispatch，不进事件流与续跑快照。"""

    async def test_secret_never_leaks_into_events_or_snapshot(self) -> None:
        import agent_runtime

        self.set_vault([self.entry("GH_TOKEN", SECRET)])

        class FakeHook:
            def __init__(self) -> None:
                self.states: list[dict] = []

            def resume(self):
                return None

            def checkpoint(self, state: dict) -> None:
                self.states.append(state)

            def clear(self) -> None:
                pass

        dispatched: list[dict] = []

        async def fake_dispatch(name: str, arguments: dict) -> dict:
            dispatched.append(arguments)
            return {"ok": True, "output": "工具看到了 " + SECRET}

        async def fake_stream(provider, model_id, messages, tools=None):
            yield {"type": "tool_calls", "calls": [
                {"id": "c1", "function": {"name": "fake",
                                          "arguments": json.dumps({"token": "|GH_TOKEN|"})}}]}

        hook = FakeHook()
        with mock.patch.object(agent_runtime, "resolve_provider",
                               return_value=({"id": "p", "name": "P"}, "m")), \
                mock.patch.object(agent_runtime.ai_client, "model_type_of",
                                  return_value="text_generation"), \
                mock.patch.object(agent_runtime.ai_client, "fallback_model_candidates",
                                  return_value=[]), \
                mock.patch.object(agent_runtime.ai_client, "stream_chat", new=fake_stream), \
                mock.patch.object(agent_runtime, "_dispatch", new=fake_dispatch), \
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
                "用密钥", [], skill_names=[], hook=hook)]

        self.assertTrue(dispatched, "未派发工具")
        self.assertEqual(dispatched[0]["token"], SECRET, "真实值必须传给工具")
        blob = json.dumps(events, ensure_ascii=False)
        self.assertNotIn(SECRET, blob, "真实值泄漏进事件流")
        self.assertIn("|GH_TOKEN|", blob, "事件流应保留占位符")
        snapshot = json.dumps(hook.states, ensure_ascii=False)
        self.assertNotIn(SECRET, snapshot, "真实值泄漏进续跑快照")

    async def test_missing_key_is_rejected_without_dispatch(self) -> None:
        import agent_runtime
        self.set_vault([])
        dispatched: list[dict] = []

        async def fake_dispatch(name: str, arguments: dict) -> dict:
            dispatched.append(arguments)
            return {"ok": True, "output": "ok"}

        async def fake_stream(provider, model_id, messages, tools=None):
            yield {"type": "tool_calls", "calls": [
                {"id": "c1", "function": {"name": "fake",
                                          "arguments": json.dumps({"token": "|UNKNOWN|"})}}]}

        with mock.patch.object(agent_runtime, "resolve_provider",
                               return_value=({"id": "p", "name": "P"}, "m")), \
                mock.patch.object(agent_runtime.ai_client, "model_type_of",
                                  return_value="text_generation"), \
                mock.patch.object(agent_runtime.ai_client, "fallback_model_candidates",
                                  return_value=[]), \
                mock.patch.object(agent_runtime.ai_client, "stream_chat", new=fake_stream), \
                mock.patch.object(agent_runtime, "_dispatch", new=fake_dispatch), \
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
                "用密钥", [], skill_names=[])]

        self.assertEqual(dispatched, [], "未配置键不应派发工具")
        self.assertTrue(any("未配置" in str(e.get("output") or "") for e in events))
        self.assertFalse(any(e.get("ok") for e in events if e.get("event") == "tool_end"))


if __name__ == "__main__":
    unittest.main()
