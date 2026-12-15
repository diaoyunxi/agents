#!/usr/bin/env python3
"""内置轻量窗口与端口探活的回归测试（不创建真实窗口、不打开系统浏览器）。"""

from __future__ import annotations

import http.server
import os
import socket
import sys
import threading
import unittest
from unittest import mock

import embedded_browser as eb
import main


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"ok":true}')

    def log_message(self, *args: object) -> None:
        return None


class ModeTests(unittest.TestCase):
    def test_mode_falls_back_to_embedded(self) -> None:
        with mock.patch("config.get", return_value="bogus"):
            self.assertEqual(eb.mode(), "embedded")
        with mock.patch("config.get", return_value=" NONE "):
            self.assertEqual(eb.mode(), "none")

    def test_window_options_are_clamped(self) -> None:
        with mock.patch("config.get", return_value={"width": 10, "height": 99999, "title": "X"}):
            opts = eb.window_options()
        self.assertEqual(opts["width"], 640)
        self.assertEqual(opts["height"], 2160)
        self.assertEqual(opts["title"], "X")

    def test_no_display_means_no_window(self) -> None:
        with mock.patch.object(eb, "has_display", return_value=False), \
                mock.patch.dict(sys.modules, {"webview": object()}):
            self.assertFalse(eb.gui_available())
            self.assertFalse(eb.open_window("http://127.0.0.1:6573/"))


class LaunchTests(unittest.TestCase):
    def test_none_mode_never_opens_system_browser(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_NO_BROWSER": ""}), \
                mock.patch.object(eb, "mode", return_value="none"), \
                mock.patch("webbrowser.open") as wb, \
                mock.patch("subprocess.Popen") as popen:
            self.assertFalse(eb.launch_process("http://127.0.0.1:6573/"))
            wb.assert_not_called()
            popen.assert_not_called()

    def test_no_browser_env_skips_everything(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_NO_BROWSER": "1"}), \
                mock.patch("webbrowser.open") as wb, \
                mock.patch("subprocess.Popen") as popen:
            self.assertFalse(eb.launch_process("http://127.0.0.1:6573/"))
            wb.assert_not_called()
            popen.assert_not_called()

    def test_system_mode_is_explicit_opt_in_only(self) -> None:
        with mock.patch.dict(os.environ, {"AGENTS_NO_BROWSER": ""}), \
                mock.patch.object(eb, "mode", return_value="system"), \
                mock.patch("webbrowser.open") as wb, \
                mock.patch("subprocess.Popen") as popen:
            self.assertTrue(eb.launch_process("http://127.0.0.1:6573/"))
            wb.assert_called_once()
            popen.assert_not_called()

    def test_embedded_mode_spawns_window_process_not_browser(self) -> None:
        url = "http://127.0.0.1:6573/"
        with mock.patch.dict(os.environ, {"AGENTS_NO_BROWSER": ""}), \
                mock.patch.object(eb, "mode", return_value="embedded"), \
                mock.patch.object(eb, "gui_available", return_value=True), \
                mock.patch("webbrowser.open") as wb, \
                mock.patch("subprocess.Popen") as popen:
            self.assertTrue(eb.launch_process(url))
            wb.assert_not_called()
            args = popen.call_args.args[0]
            self.assertIn("embedded_browser.py", args[1])
            self.assertEqual(args[2], url)


class HealthTests(unittest.TestCase):
    def test_health_host_normalizes_wildcard(self) -> None:
        self.assertEqual(main._health_host("0.0.0.0"), "127.0.0.1")  # noqa: S104
        self.assertEqual(main._health_host("::"), "127.0.0.1")
        self.assertEqual(main._health_host("127.0.0.1"), "127.0.0.1")

    def test_wait_health_succeeds_when_server_ready(self) -> None:
        server = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertTrue(main._wait_health("127.0.0.1", server.server_address[1], timeout=2.0))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_wait_health_times_out_on_closed_port(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = sock.getsockname()[1]
        self.assertFalse(main._wait_health("127.0.0.1", closed_port, timeout=0.3))
        self.assertFalse(main._wait_health("127.0.0.1", closed_port, timeout=1.0,
                                           stopped=lambda: True))


if __name__ == "__main__":
    unittest.main()
