#!/usr/bin/env python3
"""report_generate 的 outputPath 不能写出工作区。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import config
from tools.report_generate import tools as report_generate

SECTIONS = [{"heading": "章节", "content": "正文"}]


class ReportGenerateSandboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agents_ws_")
        self.ws = Path(self.tmp.name)
        self.outside = self.ws.parent / "escape_report.md"

    def tearDown(self) -> None:
        self.outside.unlink(missing_ok=True)
        self.tmp.cleanup()

    def test_relative_path_inside_workspace(self) -> None:
        with config.use_workspace(str(self.ws)):
            res = report_generate.run("标题", SECTIONS, outputPath="docs/report.md")
        self.assertNotEqual(res.get("ok"), False)
        self.assertTrue((self.ws / "docs" / "report.md").exists())

    def test_parent_traversal_rejected(self) -> None:
        with config.use_workspace(str(self.ws)):
            res = report_generate.run("标题", SECTIONS, outputPath="../escape_report.md")
        self.assertEqual(res.get("ok"), False)
        self.assertIn("超出工作区", res.get("output", ""))
        self.assertFalse(self.outside.exists())

    def test_absolute_path_outside_rejected(self) -> None:
        with config.use_workspace(str(self.ws)):
            res = report_generate.run("标题", SECTIONS, outputPath=str(self.outside))
        self.assertEqual(res.get("ok"), False)
        self.assertIn("超出工作区", res.get("output", ""))
        self.assertFalse(self.outside.exists())


if __name__ == "__main__":
    unittest.main()
