#!/usr/bin/env python3
"""启动入口：默认启动 Web 服务（默认 6573 端口）；``main.py tui`` 启动终端界面。

``main.py -h`` / ``--help`` 查看用法。
"""

from __future__ import annotations

import os
import sys
import threading
import webbrowser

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
    print("示例:")
    print("  python3 main.py")
    print("  python3 main.py tui")
    print("  python3 main.py daemon status")


def main() -> None:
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
        config.ensure_credentials()
        _check_workspace(config.load())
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
    url = "http://{0}:{1}/".format("localhost" if host in ("0.0.0.0", "127.0.0.1") else host, port)
    auth = cfg.get("auth", {})
    print("=" * 62)
    print(" Agents 已启动: " + url)
    if not auth.get("setup_done"):
        print(" 初始账号: " + str(auth.get("username", "admin")) + " / " + str(auth.get("password", "(已自动生成)")))
        print(" 请尽快在设置页面中修改默认密码！")
    print("=" * 62)
    # 自动更新重启时由 updater.py 设置此变量，避免重复弹出浏览器
    if not os.environ.get("AGENTS_NO_BROWSER"):
        # 延迟 1 秒再开浏览器，确保服务已就绪
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run("app:app", host=host, port=port, reload=False, log_level="info")


if __name__ == "__main__":
    main()
