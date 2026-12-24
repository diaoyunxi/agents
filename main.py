#!/usr/bin/env python3
"""启动入口：默认启动 Web 服务（默认 6573 端口）；``main.py tui`` 启动终端界面。

``main.py -h`` / ``--help`` 查看用法。
"""

from __future__ import annotations

import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable

import uvicorn

import config


def _check_workspace(cfg: dict) -> None:
    """检查默认工作区是否合法；不合法时红色警告并退出。"""
    try:
        ws = config.workspace_dir()
    except config.WorkspaceError as exc:
        red = "\033[91m"
        reset = "\033[0m"
        print(f"{red}⚠ 工作区错误{reset}: {exc}")
        print(f"{red}  工作区必须显式设置为存在的目录（支持 ~ 或绝对路径，不支持相对路径）。{reset}")
        print(f"{red}  请在 config.json 中设置 server.workspace 为一个已存在的目录路径，然后重新启动。{reset}")
        sys.exit(1)
    print(" 工作区: " + str(ws))


def _print_usage() -> None:
    """打印顶层用法；不依赖配置，可在任何环境下执行。"""
    print("用法: python3 main.py [命令] [参数]")
    print()
    print("命令:")
    print("  (无参数)              启动 Web 服务（默认端口 6573）")
    print("  tui [参数]            启动终端界面（TUI，别名 cli；main.py tui -h 查看参数）")
    print("  daemon <action>       管理后台守护进程")
    print("                        action: start|stop|restart|status")
    print("  -h, --help            显示本帮助并退出")
    print()
    print("Web 服务端口就绪后会打开内置轻量窗口（ui.browser 可改为 system / none）。")
    print()
    print("示例:")
    print("  python3 main.py")
    print("  python3 main.py tui")
    print("  python3 main.py daemon status")


def _health_host(host: str) -> str:
    """0.0.0.0 / :: 是监听地址，探活要换成可连接的本机地址。"""
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host  # noqa: S104


def _wait_health(
    host: str,
    port: int,
    timeout: float = 20.0,
    stopped: Callable[[], bool] | None = None,
) -> bool:
    """轮询 /api/health，确认端口真正监听并可用后才允许开窗。"""
    url = f"http://{_health_host(host)}:{port}/api/health"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stopped is not None and stopped():
            return False
        try:
            # URL 由本机 host/port 固定构造，仅访问本服务的 /api/health。
            with urllib.request.urlopen(url, timeout=0.5) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            pass
        time.sleep(0.1)
    return False


def _serve_with_window(host: str, port: int, url: str) -> None:
    """前台 Web 模式：服务跑在后台线程，主线程跑 GUI 消息循环。

    pywebview 的 GUI 循环必须位于主线程且是阻塞的，关窗后设置 should_exit
    让 uvicorn 优雅退出，因此前台模式下「关窗 = 停服务」。
    """
    from embedded_browser import open_window

    class _ThreadedServer(uvicorn.Server):
        def install_signal_handlers(self) -> None:
            # 子线程不允许注册信号处理器；Ctrl+C 由主线程处理。
            return None

    server = _ThreadedServer(
        uvicorn.Config("app:app", host=host, port=port, reload=False, log_level="info")
    )
    thread = threading.Thread(target=server.run, name="uvicorn", daemon=True)
    thread.start()
    try:
        if not _wait_health(host, port, 20.0, lambda: not thread.is_alive() or server.should_exit):
            print("[内置窗口] 服务未在 20 秒内就绪，请查看启动日志；地址: " + url)
            return
        try:
            ok = open_window(url, overlay=True)
        except KeyboardInterrupt:
            ok = True
        if not ok:
            # 运行时才发现 WebView 不可用：只打印地址，服务继续跑，Ctrl+C 退出。
            print("服务仍在运行: " + url + "（Ctrl+C 退出）")
            try:
                while thread.is_alive():
                    thread.join(0.2)
            except KeyboardInterrupt:
                pass
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _serve(host: str, port: int, url: str) -> None:
    """按 ui.browser 决定窗口形态；无 GUI / 纯服务模式都不弹系统浏览器。"""
    from embedded_browser import gui_available, mode

    if not os.environ.get("AGENTS_NO_BROWSER"):
        browser_mode = mode()
        if browser_mode == "system":
            # 显式逃生开关：恢复旧行为，仍由前台服务线程承载。
            import webbrowser

            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        elif browser_mode == "embedded":
            if gui_available():
                _serve_with_window(host, port, url)
                return
            print("[内置窗口] 未检测到图形界面或 pywebview 运行库，仅启动服务: " + url)
    uvicorn.run("app:app", host=host, port=port, reload=False, log_level="info")


def main() -> None:
    if os.environ.get("AGENTS_UPDATED"):
        print("[自更新] 已完成更新，恢复内置窗口")
    # python3 main.py -h|--help -> 查看用法
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        _print_usage()
        return

    # python3 main.py daemon start|stop|status|restart -> 管理后台守护进程
    if len(sys.argv) > 1 and sys.argv[1] == "daemon":
        import daemon

        action = sys.argv[2] if len(sys.argv) > 2 else "start"
        if action in ("-h", "--help"):
            print("用法: python3 main.py daemon start|stop|restart|status")
            return
        if action == "--run":  # 内部：由 daemon start 拉起的真实服务进程
            config.ensure_credentials()
            _check_workspace(config.load())
            raise SystemExit(daemon.run_foreground())
        cfg = config.ensure_credentials()
        _check_workspace(config.load())
        # daemon.start() 把子进程输出重定向到日志文件；首次生成的凭据必须在
        # 管理命令的终端里显示，否则用户无法按文档登录。
        if action in ("start", "restart"):
            auth = cfg.get("auth", {}) or {}
            if not auth.get("setup_done"):
                print("=" * 62)
                print(" 初始账号: " + str(auth.get("username", "admin")) + " / " + str(auth.get("password", "(已自动生成)")))
                print(" 请尽快在设置页修改初始密码！")
                print("=" * 62)
        if action == "start":
            daemon.start()
        elif action == "stop":
            daemon.stop()
        elif action == "restart":
            daemon.stop()
            daemon.start()
        elif action in ("status", "-s"):
            raise SystemExit(daemon.status())
        else:
            print("用法: python3 main.py daemon start|stop|restart|status")
            raise SystemExit(2)
        return

    # python3 main.py tui|cli  -> 终端客户端（连接守护进程执行任务）
    if len(sys.argv) > 1 and sys.argv[1] in ("tui", "cli"):
        config.ensure_credentials()
        _check_workspace(config.load())
        from cli import run_cli

        run_cli(sys.argv[2:])
        return

    cfg = config.ensure_credentials()
    server = cfg.get("server", {}) or {}
    host = server.get("host", "127.0.0.1")
    port = int(server.get("port", 6573))
    _check_workspace(cfg)
    display_host = "localhost" if host in ("0.0.0.0", "127.0.0.1") else host  # noqa: S104
    url = f"http://{display_host}:{port}/"
    auth = cfg.get("auth", {})
    print("=" * 62)
    print(" Agents 已启动: " + url)
    if not auth.get("setup_done"):
        print(" 初始账号: " + str(auth.get("username", "admin")) + " / " + str(auth.get("password", "(已自动生成)")))
        print(" 请尽快在设置页修改初始密码！")
    print("=" * 62)
    _serve(host, port, url)


if __name__ == "__main__":
    main()
