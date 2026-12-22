#!/usr/bin/env python3
"""report_generate 的 outputPath 不能写出工作区。"""

from __future__ import annotations

import tempfile
import unittest
import uuid
from pathlib import Path

import config
from tools.report_generate import tools as report_generate

SECTIONS = [{"heading": "章节", "content": "正文"}]


class ReportGenerateSandboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="agents_ws_")
        self.ws = Path(self.tmp.name)
        # 每个用例使用自己的外部路径，避免与并发用例/既有文件互相干扰
        self.outside = self.ws.parent / f"escape_report_{uuid.uuid4().hex}.md"

    def tearDown(self) -> None:
        # 唯一命名保证这里只会删掉本用例自己的文件，不会误删既有/并发文件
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

    def test_default_names_do_not_collide(self) -> None:
        with config.use_workspace(str(self.ws)):
            first = report_generate.run("标题", SECTIONS)
            second = report_generate.run("标题", SECTIONS)
        files = sorted(p.name for p in self.ws.glob("report_*.md"))
        self.assertEqual(len(files), 2, "同一秒内的两次默认命名不应覆盖")
        self.assertNotEqual(first.get("output"), second.get("output"))

    def test_symlinked_parent_is_not_followed(self) -> None:
        external = Path(self.tmp.name + "_outside")
        external.mkdir(exist_ok=True)
        try:
            (self.ws / "link").symlink_to(external, target_is_directory=True)
            with config.use_workspace(str(self.ws)):
                res = report_generate.run("标题", SECTIONS, outputPath="link/report.md")
            self.assertEqual(res.get("ok"), False)
            self.assertFalse((external / "report.md").exists())
        finally:
            (external / "report.md").unlink(missing_ok=True)
            external.rmdir()


if __name__ == "__main__":
    unittest.main()
