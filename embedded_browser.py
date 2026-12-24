#!/usr/bin/env python3
"""内置轻量浏览器窗口：用 pywebview 显示本地 Web UI，仅作页面展示。

- ``ui.browser=embedded``（默认）：无地址栏/标签/书签的 WebView 窗口，复用系统
  WebView 内核（Windows WebView2 / macOS WKWebView / Linux WebKitGTK），不内置
  Chromium，体积最小。
- ``ui.browser=system``：显式逃生开关，使用系统默认浏览器。
- ``ui.browser=none``、设置了 ``AGENTS_NO_BROWSER``、无图形界面或缺少运行库：
  只打印访问地址，不弹任何窗口、也**不回退**系统浏览器。

也可独立运行::

    python3 embedded_browser.py http://127.0.0.1:6573/
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / ".webview_data"
OVERLAY_TITLE = "Agents Overlay"

VALID_MODES = ("embedded", "system", "none")


def desktop_overlay_available() -> tuple[bool, str]:
    """桌面透明置顶窗口是否可用：只探测，不创建窗口、不静默假设可用。"""
    if os.environ.get("AGENTS_ANDROID"):
        return False, "mobile_webview"
    if not has_display():
        return False, "no_display"
    try:
        import webview  # noqa: F401
    except Exception as exc:  # 缺 pywebview 或平台运行库
        return False, f"webview_unavailable:{exc}"
    return True, "desktop_webview"


class OverlayAPI:
    """主窗口 → 透明 overlay 窗口的显示旁路（js_api）。

    前端收到 gui_event 后调用，本层只转发渲染数据，不参与闸判定，也不把
    每步实时反馈送进关键回路；窗口不可用时返回 capability 让前端显式降级。
    """

    def __init__(self, enabled: bool, reason: str) -> None:
        self.enabled = enabled
        self.reason = reason

    def capability(self) -> dict:
        return {"enabled": self.enabled, "reason": self.reason, "kind": "desktop_overlay"}

    def _push(self, fn: str, payload: Any) -> bool:
        if not self.enabled:
            return False
        try:
            import webview

            for win in list(webview.windows):
                if win.title != OVERLAY_TITLE:
                    continue
                script = f"window.GUIOverlay && window.GUIOverlay.{fn}(" + \
                         json.dumps(payload, ensure_ascii=False) + ")"
                win.evaluate_js(script)
                return True
        except Exception as exc:  # 窗口已关闭、WebView 不支持等：显式降级
            print("[overlay] 转发失败，显示旁路降级: " + str(exc))
        return False

    def status(self, text: str, kind: str = "") -> bool:
        return self._push("status", {"text": text, "kind": kind or ""})

    def highlight(self, payload: dict) -> bool:
        return self._push("highlight", payload or {})

    def hide(self) -> bool:
        return self._push("hide", {})


def mode() -> str:
    """读取窗口模式；非法值一律按 embedded 处理。"""
    import config

    raw = str(config.get("ui.browser", "embedded") or "embedded").strip().lower()
    return raw if raw in VALID_MODES else "embedded"


def window_options() -> dict[str, Any]:
    """读取窗口外观配置，做范围收敛，避免异常尺寸。"""
    import config

    win = config.get("ui.window", {}) or {}

    def _int(key: str, default: int, low: int, high: int) -> int:
        try:
            value = int(win.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(low, min(high, value))

    return {
        "title": str(win.get("title") or "Agents"),
        "width": _int("width", 1280, 640, 3840),
        "height": _int("height", 820, 400, 2160),
    }


def has_display() -> bool:
    """无桌面会话（SSH / Docker / CI）时不应尝试创建窗口。"""
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def gui_available() -> bool:
    """是否具备打开 WebView 窗口的条件：只做检测，不创建窗口。"""
    if not has_display():
        return False
    try:
        import webview  # noqa: F401
    except Exception:  # 缺 pywebview 或平台运行库
        return False
    return True


def open_window(url: str, *, overlay: bool = False) -> bool:
    """在**主线程**阻塞显示窗口，关窗后返回；失败返回 False（绝不回退系统浏览器）。

    pywebview 的 GUI 消息循环必须在主线程且是阻塞的，因此调用方需要把 Web
    服务放到后台线程，再把主线程交给本函数。桌面端可同时创建透明置顶
    overlay 窗口（显示旁路），多个窗口共用同一次 webview.start。
    """
    if not gui_available():
        return False
    import webview

    opts = window_options()
    ok, reason = desktop_overlay_available() if overlay else (False, "disabled")
    api = OverlayAPI(ok, reason)
    if overlay and not ok:
        print("[overlay] 桌面透明窗口不可用，显示槽显式降级: " + reason)
    try:
        # private_mode=False + storage_path：保留登录会话，避免每次重开都要登录。
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        webview.create_window(
            opts["title"], url,
            width=opts["width"], height=opts["height"],
            min_size=(800, 600), js_api=api,
        )
        if ok:
            try:
                screens = getattr(webview, "screens", None) or []
                w = int(getattr(screens[0], "width", 0)) if screens else 0
                h = int(getattr(screens[0], "height", 0)) if screens else 0
            except Exception:
                w = h = 0
            if not w or not h:
                w, h = 1920, 1080
                print("[overlay] 未取得屏幕尺寸，按默认分辨率创建并留降级标记")
            from urllib.parse import urljoin
            webview.create_window(
                OVERLAY_TITLE, urljoin(url, "/static/overlay.html"),
                width=w, height=h, x=0, y=0,
                frameless=True, easy_drag=False, on_top=True,
                transparent=True, resizable=False,
            )
        webview.start(private_mode=False, storage_path=str(DATA_DIR))
    except Exception as exc:  # 平台运行库缺失、无 GUI 会话等
        print("[内置窗口] 无法打开 WebView，请自行访问: " + url)
        print("[内置窗口] 原因: " + str(exc))
        return False
    return True


def launch_process(url: str, cwd: Path | None = None, log_path: Path | None = None) -> bool:
    """以独立进程拉起窗口（守护进程模式用）：命令立即返回，关窗不影响后台服务。"""
    if os.environ.get("AGENTS_NO_BROWSER"):
        return False
    current = mode()
    if current == "none":
        print("已跳过内置窗口（ui.browser=none）: " + url)
        return False
    if current == "system":
        import webbrowser

        webbrowser.open(url)
        return True
    if not gui_available():
        print("[内置窗口] 未检测到图形界面或 pywebview 运行库，请自行访问: " + url)
        return False

    cmd = [sys.executable, str(BASE_DIR / "embedded_browser.py"), url, "--overlay"]
    kwargs: dict[str, Any] = {
        "cwd": str(cwd or BASE_DIR),
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "nt":  # pragma: no cover
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | \
            getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        if log_path is not None:
            # Popen 会继承 fd，父进程随后关闭句柄不影响子进程写日志。
            with log_path.open("a", encoding="utf-8") as handle:
                kwargs["stdout"] = handle
                kwargs["stderr"] = subprocess.STDOUT
                subprocess.Popen(cmd, **kwargs)
        else:
            kwargs["stdout"] = subprocess.DEVNULL
            kwargs["stderr"] = subprocess.DEVNULL
            subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        print("[内置窗口] 启动失败: " + str(exc) + "；请自行访问: " + url)
        return False
    return True


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else ""
    if not url:
        print("用法: python3 embedded_browser.py <url>")
        return 2
    if os.environ.get("AGENTS_NO_BROWSER") or mode() == "none":
        print("已跳过内置窗口: " + url)
        return 0
    if mode() == "system":
        import webbrowser

        webbrowser.open(url)
        return 0
    if not open_window(url, overlay="--overlay" in sys.argv[2:]):
        print("[内置窗口] 未检测到图形界面或 pywebview 运行库，请自行访问: " + url)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
