#!/usr/bin/env python3
"""守护进程管理。

后台常驻运行 FastAPI 服务（也就是任务执行器），CLI 与 WebUI 都只作为客户端
通过 WebSocket 连接它。这样关闭终端、退出 CLI、关闭浏览器都不会中断正在
运行的 agent 任务；只有主动停止守护进程才会终止任务。
"""
from __future__ import annotations

import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import config

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

BASE_DIR = Path(__file__).resolve().parent
PID_FILE = BASE_DIR / ".daemon.pid"
TOKEN_FILE = BASE_DIR / ".daemon_token"
LOG_FILE = BASE_DIR / "daemon.log"
LOCK_FILE = BASE_DIR / ".daemon.start.lock"

START_TIMEOUT = 20.0


def port() -> int:
    return int(config.get("server.port", 6573) or 6573)


def host() -> str:
    h = str(config.get("server.host", "127.0.0.1") or "127.0.0.1")
    return "127.0.0.1" if h in ("0.0.0.0", "::", "") else h


def ws_url() -> str:
    return "ws://{0}:{1}/ws".format(host(), port())


def http_url() -> str:
    return "http://{0}:{1}/".format(host(), port())


def read_token() -> str:
    """读取本地 CLI 凭据；不存在时返回空串。"""
    try:
        return TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_token() -> str:
    """确保本地 CLI 凭据存在（仅本机可读），守护进程与 CLI 共用。"""
    token = read_token()
    if token:
        return token
    token = secrets.token_urlsafe(32)
    try:
        config._write_secret_file(TOKEN_FILE, token)
        # 已经存在的旧文件也要收紧权限
        if os.name != "nt":
            os.chmod(TOKEN_FILE, 0o600)
    except OSError:
        pass
    return token


def read_pid() -> int | None:
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def port_open() -> bool:
    try:
        with socket.create_connection((host(), port()), timeout=0.4):
            return True
    except OSError:
        return False


def daemon_pid_alive() -> bool:
    """只按 PID 文件判断守护进程是否存活（不把第三方占用的端口算作守护进程）。"""

    pid = read_pid()
    return pid is not None and _alive(pid)


def is_running() -> bool:
    if daemon_pid_alive():
        return True
    # 兼容用 `python3 main.py` 前台启动、没有 PID 文件的情况
    return port_open()


class _StartupLock:
    """跨进程串行化启动，避免两个 start 同时写 PID_FILE 留下陈旧 PID。"""

    def __enter__(self):
        self._fh = None
        if fcntl is not None:
            self._fh = open(LOCK_FILE, "a+")
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *args):
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()


def start(open_browser: bool = True) -> bool:
    """在后台启动守护进程；已在运行或端口被第三方占用时返回 False。"""
    with _StartupLock():
        if daemon_pid_alive():
            print("守护进程已在运行: " + http_url())
            return False
        # 没有存活的守护进程但端口被占用：不能把它当成自己的守护进程，
        # 也不能盲目 spawn 一个必然绑定失败的子进程。
        if port_open():
            print("守护进程未运行，但端口已被其它程序占用: " + http_url(), file=sys.stderr)
            return False
        return _start_locked(open_browser)


def _start_locked(open_browser: bool) -> bool:
    ensure_token()
    env = os.environ.copy()
    env["AGENTS_NO_BROWSER"] = "1"       # 服务本身不开浏览器
    env["AGENTS_DAEMON"] = "1"           # 标记由守护进程管理器启动
    cmd = [sys.executable, str(BASE_DIR / "main.py"), "daemon", "--run"]
    log_fh = LOG_FILE.open("a", encoding="utf-8")
    kwargs: dict = {
        "cwd": str(BASE_DIR),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": log_fh,
        "stderr": subprocess.STDOUT,
    }
    if os.name == "nt":  # pragma: no cover
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | \
            getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    finally:
        log_fh.close()
    PID_FILE.write_text(str(proc.pid), encoding="utf-8")

    deadline = time.time() + START_TIMEOUT
    while time.time() < deadline:
        if port_open():
            print("守护进程已启动 (pid={0}): {1}".format(proc.pid, http_url()))
            print("日志: " + str(LOG_FILE))
            if open_browser and not os.environ.get("AGENTS_NO_BROWSER"):
                # 窗口是独立进程：daemon start 立即返回，关窗不影响后台任务。
                from embedded_browser import launch_process

                launch_process(http_url(), cwd=BASE_DIR, log_path=LOG_FILE)
            return True
        if proc.poll() is not None:
            print("守护进程启动失败，请查看日志: " + str(LOG_FILE), file=sys.stderr)
            return False
        time.sleep(0.1)
    print("守护进程启动超时，请查看日志: " + str(LOG_FILE), file=sys.stderr)
    return False


def stop() -> bool:
    """停止守护进程；等待其退出后清理 PID 文件。"""
    pid = read_pid()
    if pid is None or not _alive(pid):
        PID_FILE.unlink(missing_ok=True)
        print("守护进程未运行")
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.time() + START_TIMEOUT
    while time.time() < deadline and _alive(pid):
        time.sleep(0.1)
    if _alive(pid):  # pragma: no cover - 兜底强杀
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    PID_FILE.unlink(missing_ok=True)
    print("守护进程已停止")
    return True


def status() -> int:
    pid = read_pid()
    alive = pid is not None and _alive(pid)
    print("守护进程: " + ("运行中 (pid={0})".format(pid) if alive else "未运行"))
    print("监听地址: " + http_url())
    print("端口连通: " + ("是" if port_open() else "否"))
    print("CLI 凭据: " + ("已生成" if read_token() else "未生成"))
    print("日志: " + str(LOG_FILE))
    return 0 if alive or port_open() else 1


def ensure_started() -> bool:
    """CLI/WebUI 连接前调用：没有守护进程就自动拉起一个。"""
    if daemon_pid_alive():
        return False
    return start(open_browser=False)


def run_foreground() -> int:
    """前台运行（由 `main.py daemon --run` 调用）。"""
    import uvicorn

    ensure_token()
    uvicorn.run("app:app", host=str(config.get("server.host", "127.0.0.1") or "127.0.0.1"),
                port=port(), reload=False, log_level="info")
    return 0
