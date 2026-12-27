#!/usr/bin/env python3
"""组装 p4a webview bootstrap 的私有目录（android/app/）。

把仓库源码与 web 静态资源复制进来，写入 Android 专用 main.py 与默认
config.json；不改变仓库源码。构建后产物在 android/bin/。

用法：python3 android/prepare.py [--arch arm64-v8a] [--clean]
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ANDROID = ROOT / "android"
APP = ANDROID / "app"

EXCLUDE_DIRS = {
    ".git", ".github", "__pycache__", ".buildozer", "bin", "dist",
    "worker_logs", ".worker_state", ".gui_runtime", "chat", "tests",
    "android", ".pytest_cache", ".ruff_cache", "venv", ".venv",
}
EXCLUDE_FILES = {"config.json", "config.json.example", "AGENTS.md", ".DS_Store"}
INCLUDE_EXTS = {
    ".py", ".pyi", ".html", ".js", ".css", ".json", ".yaml", ".md",
    ".png", ".jpg", ".svg", ".txt", ".ico", ".woff2",
}
# 仅供 CI 使用，APK 内不需要
SKIP_PATHS = {"spec/fixtures"}


def _copy_tree(src: Path, dst: Path) -> int:
    count = 0
    for path in sorted(src.rglob("*")):
        rel = path.relative_to(ROOT)
        parts = rel.parts
        if any(p in EXCLUDE_DIRS for p in parts[:-1]):
            continue
        if path.is_dir():
            continue
        if path.name in EXCLUDE_FILES or path.suffix.lower() not in INCLUDE_EXTS:
            continue
        if any(str(rel).startswith(p + "/") or str(rel) == p for p in SKIP_PATHS):
            continue
        out = dst / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, out)
        count += 1
    return count


MAIN_PY = '''"""Android (p4a webview bootstrap) 入口：本地端口承载「连接目标」入口页。

APK 自带 Python 运行时与完整项目源码；WebView 由 Java 侧承载并加载
http://127.0.0.1:6573/。连接页可填任意 http(s) URL（含 cloudflared 隧道域名），
点「连接远端服务」后 WebView 导航到该地址，前端 WS 按 location.host 构造 wss/ws；
点「使用本机服务」则透传给 APK 自带的完整后端。
不打开任何系统/内置窗口，不拉起 worker 子进程。若完整后端因 Android 平台缺少
桌面专有依赖而无法导入，则回退到诊断页，避免白屏并给出可读原因
（日志可通过 adb logcat -s python:D 查看）。
"""

from __future__ import annotations

import os
import sys
import traceback

os.environ["AGENTS_NO_BROWSER"] = "1"
os.environ["AGENTS_ANDROID"] = "1"

PORT = 6573
HOST = "127.0.0.1"

# 私有目录（p4a 解压后）可写：config.json / chat/ / 快照都落在这里
os.chdir(os.path.dirname(os.path.abspath(__file__)))


def _diagnostic_app(reason: str):
    """最小 ASGI 应用：显示静态前端不可用时给出诊断信息。"""
    body = (
        "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'>"
        "<title>Agents · Android</title><body style='font-family:sans-serif;padding:24px'>"
        "<h2>Agents Android 版</h2><p>完整后端未能启动，已降级为诊断页。</p>"
        "<pre style='white-space:pre-wrap;background:#eee;padding:12px'>"
        + reason.replace("&", "&amp;").replace("<", "&lt;")
        + "</pre><p>桌面/服务器版请访问本项目 Releases 中的 Windows / DEB 包。</p>"
        "</body></html>"
    ).encode("utf-8")

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/html; charset=utf-8")]})
        await send({"type": "http.response.body", "body": body})

    return app


def _backend():
    try:
        from app import app as application  # 完整 FastAPI 后端
        print("[agents-android] 完整后端已加载")
        return application
    except Exception:  # noqa: BLE001
        reason = traceback.format_exc()
        print("[agents-android] 完整后端不可用，回退诊断页:\\n" + reason)
        return _diagnostic_app(reason)


def main() -> None:
    import uvicorn

    from android_connect import ConnectApp

    base = os.path.dirname(os.path.abspath(__file__))
    application = ConnectApp(_backend(), base)
    try:
        uvicorn.run(application, host=HOST, port=PORT, log_level="info")
    except Exception:  # noqa: BLE001
        print("[agents-android] uvicorn 启动失败:\\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
'''

DEFAULT_CONFIG = {
    "server": {"host": "127.0.0.1", "port": 6573, "workspace": "."},
    "auth": {"enabled": True, "username": "root", "password": "", "setup_done": False},
    "ai": {"active_provider_id": "", "active_model": "", "max_tokens": 8192,
           "temperature": 0.7, "timeout": 180, "max_retries": 7,
           "use_function_calling": True},
    "providers": [],
    "vault": [],
    "compression": {"enabled": True, "context_window": 128000, "trigger_ratio": 0.8,
                    "trigger_chars": 0, "keep_recent_tool_rounds": 2,
                    "max_output_chars": 2000, "dedupe": True, "min_gain_ratio": 0.05},
    "gui_runtime": {"enabled": False, "profile": "real"},
    "ui": {"theme": "dark", "browser": "none",
           "window": {"width": 1280, "height": 820, "title": "Agents"}},
}


def build() -> dict:
    if APP.exists():
        shutil.rmtree(APP)
    APP.mkdir(parents=True)
    n = _copy_tree(ROOT, APP)
    (APP / "main.py").write_text(MAIN_PY, encoding="utf-8")
    # 连接页模块放在 android/ 下（不进桌面打包），组装时显式放进私有目录
    (APP / "android_connect.py").write_text(
        (ANDROID / "connect.py").read_text(encoding="utf-8"), encoding="utf-8")
    (APP / "config.json").write_text(
        json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"files": n + 3, "dir": str(APP),
            "has_connect": (APP / "android_connect.py").exists(),
            "has_index": (APP / "web" / "index.html").exists(),
            "has_app": (APP / "app.py").exists()}


def main_cli() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--arch", default="", help="仅用于日志；实际 arch 由 buildozer spec 决定")
    ap.add_argument("--clean", action="store_true", help="只清理私有目录")
    args = ap.parse_args()
    if args.clean:
        if APP.exists():
            shutil.rmtree(APP)
        print("已清理", APP)
        return
    info = build()
    print(json.dumps(info, ensure_ascii=False))
    assert info["has_index"] and info["has_app"] and info["has_connect"], \
        "私有目录缺少入口、静态资源或连接页模块"


if __name__ == "__main__":
    main_cli()
