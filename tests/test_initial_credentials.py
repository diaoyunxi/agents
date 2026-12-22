#!/usr/bin/env python3
"""首次启动凭据：示例配置不得带固定口令，占位口令必须触发随机生成。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import config

EXAMPLE_PLACEHOLDER = "<首次启动后请在设置页修改>"


class InitialCredentialsTest(unittest.TestCase):
    def test_example_config_has_empty_password(self) -> None:
        example = json.loads(
            (Path(config.BASE_DIR) / "config.json.example").read_text(encoding="utf-8")
        )
        self.assertEqual(example["auth"]["password"], "")

    def test_placeholder_password_is_rotated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agents_cfg_") as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"auth": {"password": EXAMPLE_PLACEHOLDER}}), encoding="utf-8")
            original = config.CONFIG_PATH
            config.CONFIG_PATH = path
            try:
                cfg = config.ensure_credentials()
            finally:
                config.CONFIG_PATH = original
            password = cfg["auth"]["password"]
            self.assertTrue(password)
            self.assertNotEqual(password, EXAMPLE_PLACEHOLDER)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["auth"]["password"], password)


if __name__ == "__main__":
    unittest.main()
