#!/usr/bin/env python3
"""终端客户端：彩色输出 + ``/`` 命令 + prompt_toolkit 输入区 TUI。

通过 ``python3 main.py cli`` 启动。任务执行交给后台守护进程（与 Web UI 相同），
CLI 只通过 WebSocket 连接它：提交任务、接收事件、回答提问、停止任务。
因此退出 CLI 不会中断正在执行的任务；守护进程未启动会自动拉起。
Web UI 能做的事这里都能做：对话、模型与提供商、工具、技能、MCP、自定义
Prompt、工作区文件、配置、认证、自动更新等。

输入区由 :mod:`tui` 提供（基于 prompt_toolkit），不再手工读按键/重绘终端：
  - 直接输入文字即开始一轮对话；``$技能名`` 可指定本轮技能。
  - 输入 ``/`` 会弹出命令补全菜单（用法、参数与小字解释）；``Tab`` 补全，
    ``↑/↓`` 选择，``Esc`` 清空；``/help`` 查看全部。
  - 输入 ``\"\"\"`` 后回车进入多行编辑，再次单独输入 ``\"\"\"``（或 ``.``）结束。
  - ``Ctrl+C`` 中断当前显示，``Ctrl+D`` 或 ``/exit`` 退出。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import re
import sys
import time
import unicodedata
from typing import Any, Callable

import config
import conversation_store
from common import read_text, relative, resolve_path
from tui import TUIInput


# --------------------------------------------------------------------------- #
# 彩色输出
# --------------------------------------------------------------------------- #


class Ansi:
    RESET = "\033[0m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    ITALIC = "\033[3m"
    UNDERLINE = "\033[4m"
    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    BG_RED = "\033[41m"


def _color_enabled() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    if not sys.stdout.isatty():
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_ulong()
            kernel32.GetConsoleMode(handle, ctypes.byref(mode))
            kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:  # noqa: BLE001
            return False
    return True


USE_COLOR = _color_enabled()


def paint(text: Any, *codes: str) -> str:
    value = str(text)
    if not USE_COLOR or not codes:
        return value
    return "".join(codes) + value + Ansi.RESET


def bold(text: Any) -> str:
    return paint(text, Ansi.BOLD)


def dim(text: Any) -> str:
    return paint(text, Ansi.DIM)


def italic(text: Any) -> str:
    return paint(text, Ansi.ITALIC)


def red(text: Any) -> str:
    return paint(text, Ansi.RED)


def green(text: Any) -> str:
    return paint(text, Ansi.GREEN)


def yellow(text: Any) -> str:
    return paint(text, Ansi.YELLOW)


def blue(text: Any) -> str:
    return paint(text, Ansi.BLUE)


def magenta(text: Any) -> str:
    return paint(text, Ansi.MAGENTA)


def cyan(text: Any) -> str:
    return paint(text, Ansi.CYAN)


_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def _width(text: str) -> int:
    plain = _ANSI_RE.sub("", text)
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in plain)


def section(title: str) -> None:
    print()
    print(bold(cyan("── " + title + " ")) + dim("─" * max(2, 60 - _width(title) - 4)))


def table(headers: list[str], rows: list[list[Any]]) -> None:
    """打印简单表格，支持中文宽度对齐。"""

    cells = [[str(c) for c in row] for row in rows]
    widths = [_width(h) for h in headers]
    for row in cells:
        for i, value in enumerate(row):
            if i < len(widths):
                widths[i] = max(widths[i], _width(value))

    def render(row: list[str]) -> str:
        return "  ".join(value + " " * (widths[i] - _width(value)) if i < len(widths) else value
                         for i, value in enumerate(row)).rstrip()

    print(dim(render(headers)))
    print(dim("  ".join("─" * w for w in widths)))
    for row in cells:
        print(render(row))


def inline_md(line: str) -> str:
    """把一行 Markdown 轻量转成彩色文本（粗体/代码/链接/标题）。"""

    stripped = line.lstrip()
    indent = line[: len(line) - len(stripped)]
    heading = re.match(r"^(#{1,6})\s+(.*)$", stripped)
    if heading:
        return indent + bold(cyan(heading.group(2)))
    if re.match(r"^\s*(---+|\*\*\*+|___+)\s*$", line):
        return dim(line)
    if stripped.startswith("> "):
        return indent + dim(italic(stripped))
    bullet = re.match(r"^(\s*)([-*+]|\d+\.)\s+(.*)$", line)
    prefix = ""
    body = line
    if bullet:
        prefix = bullet.group(1) + yellow(bullet.group(2)) + " "
        body = bullet.group(3)

    parts = re.split(r"(`[^`]+`)", body)
    out: list[str] = []
    for part in parts:
        if len(part) > 1 and part.startswith("`") and part.endswith("`"):
            out.append(yellow(part[1:-1]))
            continue
        part = re.sub(r"\*\*(.+?)\*\*", lambda m: bold(m.group(1)), part)
        part = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", lambda m: italic(m.group(1)), part)
        part = re.sub(r"~~(.+?)~~", lambda m: dim(m.group(1)), part)
        part = re.sub(
            r"\[([^\]]+)\]\(([^)]+)\)",
            lambda m: cyan(m.group(1)) + dim(" (" + m.group(2) + ")"),
            part,
        )
        out.append(part)
    return prefix + "".join(out)


class LineRenderer:
    """按行渲染模型流式输出；保留实时感，同时给正文/代码上色。"""

    def __init__(self, kind: str = "answer") -> None:
        self.kind = kind
        self.buf = ""
        self.in_fence = False
        self.started = False

    def feed(self, chunk: str) -> None:
        if not chunk:
            return
        self.started = True
        self.buf += chunk.replace("\r\n", "\n").replace("\r", "\n")
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self.emit(line)

    def emit(self, line: str) -> None:
        if self.kind == "think":
            print(paint("┊ " + line, Ansi.DIM))
            return
        if line.strip().startswith("```"):
            self.in_fence = not self.in_fence
            print(paint(line, Ansi.DIM, Ansi.CYAN))
            return
        if self.in_fence:
            print(paint(line, Ansi.CYAN))
            return
        print(inline_md(line))

    def flush(self) -> None:
        if self.buf:
            self.emit(self.buf)
            self.buf = ""
        if self.kind == "think" and self.started:
            print(dim("┊"))
            self.started = False

    def print_block(self, text: str) -> None:
        """一次性渲染完整文本（用于 /show）。"""

        for line in str(text or "").splitlines():
            self.emit(line)
        self.in_fence = False


# --------------------------------------------------------------------------- #
# 命令注册表
# --------------------------------------------------------------------------- #

COMMANDS: dict[str, Callable[..., Any]] = {}


def command(path: str, usage: str, desc: str, group: str = "其它") -> Callable:
    def deco(fn: Callable) -> Callable:
        fn._cli_meta = {"path": path, "usage": usage, "desc": desc, "group": group}  # type: ignore[attr-defined]
        COMMANDS[path] = fn
        return fn

    return deco


SETTABLE: dict[str, tuple[str, str]] = {
    "ai.max_tokens": ("int", "每次回复的最大 token 数"),
    "ai.temperature": ("float", "采样温度"),
    "ai.timeout": ("int", "请求超时（秒）"),
    "ai.use_function_calling": ("bool", "使用原生函数调用"),
    "tool_limits.enabled": ("bool", "启用工具调用限制"),
    "tool_limits.max_calls_per_round": ("int", "每轮最多工具调用次数"),
    "tool_limits.max_total_calls": ("int", "单次任务工具调用总数"),
    "tool_limits.max_rounds": ("int", "最多交互轮数"),
    "tool_limits.denied_tools": ("json", "禁用工具列表（JSON 数组）"),
    "tool_limits.allowed_tools": ("json", "允许工具列表（JSON 数组）"),
    "tool_limits.require_confirmation": ("json", "需确认工具列表（JSON 数组）"),
    "server.workspace": ("path", "默认工作区目录"),
    "server.host": ("str", "Web 服务监听地址"),
    "server.port": ("int", "Web 服务端口"),
    "ui.theme": ("str", "界面主题（dark / light）"),
    "compression.enabled": ("bool", "启用代码式上下文压缩"),
    "compression.context_window": ("int", "设定的上下文长度（估算 token）"),
    "compression.trigger_ratio": ("float", "触发压缩的上下文占比（0~1）"),
    "compression.trigger_chars": ("int", "触发压缩的绝对字符数（0=关闭）"),
    "compression.keep_recent_tool_rounds": ("int", "保留最近几轮工具结果全文"),
    "compression.max_output_chars": ("int", "单条工具输出保留上限"),
    "compression.dedupe": ("bool", "折叠重复消息与重复工具输出"),
    "compression.min_gain_ratio": ("float", "压缩收益低于此比例则不改写"),
    "worker.idle_ttl": ("int", "agent 子进程空闲回收秒数"),
    "worker.max_restarts": ("int", "连续崩溃自动重拉上限"),
    "worker.restart_backoff": ("float", "崩溃重拉退避基数（秒）"),
    "worker.restart_cap": ("float", "崩溃重拉退避上限（秒）"),
    "ui.browser": ("str", "窗口模式（embedded / system / none）"),
    "ui.window.width": ("int", "内置窗口宽度"),
    "ui.window.height": ("int", "内置窗口高度"),
    "ui.window.title": ("str", "内置窗口标题"),
    "auth.enabled": ("bool", "启用 Web 登录认证"),
    "auth.username": ("str", "Web 登录用户名"),
    "web_search.provider": ("str", "联网搜索提供方"),
    "web_search.api_key": ("str", "联网搜索 API Key"),
    "web_search.max_results": ("int", "联网搜索返回条数"),
    "web_search.timeout": ("int", "联网搜索超时（秒）"),
}

# 输入 "/命令 " 后展示的子命令说明（小字提示用）
SUBCOMMANDS: dict[str, list[tuple[str, str]]] = {
    "provider": [
        ("list", "列出全部提供商与当前选择"),
        ("add", "交互式新增提供商"),
        ("edit", "交互式编辑已有提供商"),
        ("delete", "删除提供商"),
        ("select", "设为当前提供商"),
        ("test", "测试连通性 / 当前模型"),
        ("info", "查看完整配置（密钥打码）"),
    ],
    "models": [("fetch", "从 API 拉取模型列表"), ("list", "列出已缓存模型")],
    "model": [("type", "<模型> <类型> 覆盖模型类型"), ("test", "[模型] 测试推理"),
              ("invoke", "<模型> <内容> 单次推理")],
    "tools": [
        ("list", "列出工具与启用状态"),
        ("doc", "<工具名> 查看文档与参数"),
        ("toggle", "<工具名> on|off 启停单个工具"),
        ("all", "on|off 批量启停全部工具"),
        ("refresh", "重新扫描工具目录"),
        ("custom", "set|del 管理工具自定义配置"),
    ],
    "mcp": [("list", "查看服务器连接状态"), ("tools", "列出 MCP 工具"),
            ("refresh", "重新连接并加载工具"), ("add", "交互式添加服务器"),
            ("delete", "删除服务器"), ("toggle", "启停服务器")],
    "skills": [("list", "列出全部技能"), ("doc", "<技能名> 查看完整内容"),
               ("select", "<文本> 预览自动选择的技能"), ("use", "<名称...> 固定本会话技能")],
    "prompts": [("list", "列出自定义 Prompt"), ("add", "新增（多行输入，. 结束）"),
                ("edit", "<名称> 编辑"), ("toggle", "<名称> 启停"), ("delete", "<名称> 删除")],
    "update": [("check", "检查远端更新"), ("status", "查看上次更新结果"),
               ("apply", "应用更新并重启")],
    "config": [("raw", "显示含密钥的完整配置"), ("reload", "从磁盘热加载配置")],
    "auth": [("enable", "开启 Web 登录认证"), ("disable", "关闭 Web 登录认证")],
    "websearch": [("set", "<字段> <值> 修改联网搜索设置")],
    "workspace": [("chat", "<路径> 仅当前对话生效"), ("<路径>", "设置默认工作区")],
    "help": [("<命令>", "查看某个命令的详细用法")],
}

# 参数级小字说明；未列出的命令回退到注册时的 desc
DETAILS: dict[str, str] = {
    "help": "/help <命令前缀>：列出命令或查看单条用法",
    "set": "/set <配置键> <值>：值支持数字 / true,false / JSON 数组；单独 /set 可看全部键与当前值",
    "provider": "list / add / edit / delete / select / test / info 七个子命令",
    "models": "fetch [提供商] 从 API 拉取；直接回车查看已缓存模型",
    "model": "直接写模型名即选择；type 设类型、test 测试、invoke 单次推理",
    "use": "/use <提供商ID或名称> <模型名>：一次切换两项",
    "tools": "doc <工具名> / toggle <工具名> on|off / all on|off / custom set|del",
    "mcp": "add 交互式添加；refresh 重连；tools 列出工具；delete / toggle 管理",
    "skills": "对话里写 $技能名 也可指定；use <名称...> 固定本会话技能",
    "prompts": "add/edit 用多行输入，单独一行 . 结束；内容最长 20000 字",
    "workspace": "/workspace <路径> 改默认；/workspace chat <路径> 只改当前对话",
    "update": "check 检查提交；status 查看结果；apply 后台更新后重启",
    "history": "/history [条数]：默认显示最近 20 条消息",
    "open": "/open <序号|ID>：序号来自 /list",
    "delete": "/delete <序号|ID>：序号来自 /list",
    "answer": "/answer <回答>：输入选项序号或文字，回应工具弹出的确认问题",
    "temperature": "/temperature <小数>：例如 0.3",
    "maxtokens": "/maxtokens <正整数>：例如 4096",
    "timeout": "/timeout <秒数>：例如 180",
    "auth": "/auth enable|disable：切换 Web 登录认证；/passwd 修改密码",
    "config": "/config raw 显示完整配置；reload 热加载",
}


def _convert(value: str, kind: str) -> Any:
    if kind in ("auto", "json"):
        # 容忍用户给 JSON 加的单引号（例如 '["a","b"]'）
        if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
            value = value[1:-1]
    if kind == "auto":
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    if kind == "int":
        return int(value)
    if kind == "float":
        return float(value)
    if kind == "bool":
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on", "开", "是"):
            return True
        if low in ("0", "false", "no", "off", "关", "否"):
            return False
        raise ValueError("布尔值请用 true / false")
    if kind == "json":
        if value and not value.lstrip().startswith(("[", "{", '"')):
            # 允许用逗号分隔的列表输入工具名等数组字段
            return [item.strip() for item in re.split(r"[,，\s]+", value) if item.strip()]
        return json.loads(value)
    if kind == "path":
        target = config.resolve_workspace(value)
        if not target.is_dir():
            raise ValueError(f"目录不存在：{target}（工作区路径必须是已存在的目录，支持 ~ 或绝对路径）")
        return value
    return value


_SKILL_TOKEN_RE = re.compile(r"\$([A-Za-z0-9_\-\u4e00-\u9fff]+)")


def extract_skills(text: str) -> tuple[str, list[str] | None]:
    """从用户消息中提取 ``$技能名``，返回（清理后的文本, 技能列表或 None）。"""

    try:
        import skill_loader

        known = set(skill_loader.skill_names())
    except Exception:  # noqa: BLE001
        known = set()
    found = [m.group(1) for m in _SKILL_TOKEN_RE.finditer(text) if m.group(1) in known]
    cleaned = _SKILL_TOKEN_RE.sub("", text).strip()
    return cleaned, (found or None)


def _shorten(text: Any, limit: int = 160, max_lines: int = 6) -> str:
    value = str(text or "")
    lines = value.splitlines()
    out = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        out += "\n…（共 {0} 行）".format(len(lines))
    if len(out) > limit:
        out = out[:limit] + "…"
    return out


def _resolve_index(rest: list[str], items: list[dict], key: str = "id") -> str:
    """支持用序号或 id/name 前缀定位条目。"""

    token = (rest[0] if rest else "").strip()
    if not token:
        raise ValueError("请提供序号或名称")
    if token.isdigit():
        idx = int(token) - 1
        if 0 <= idx < len(items):
            return str(items[idx].get(key, ""))
        raise ValueError("序号超出范围")
    for item in items:
        for field in (key, "name", "title"):
            value = str(item.get(field, ""))
            if value == token or value.startswith(token):
                return value
    raise ValueError("未找到匹配的条目")


class CommandHints:
    """把命令注册表转换成输入提示项（usage / desc / insert / start / detail）。"""

    @staticmethod
    def _example_value(kind: str) -> str:
        return {
            "int": "40", "float": "0.3", "bool": "true", "json": '["工具名"]',
            "path": "./workspace",
        }.get(kind, "value")

    def _command_candidates(self, prefix: str) -> list[tuple[str, Callable]]:
        prefix = prefix.lstrip("/").lower()
        items = [(path, fn) for path, fn in COMMANDS.items() if path.startswith(prefix)]
        items.sort(key=lambda pair: (pair[0] != prefix, pair[0]))
        return items

    def _command_suggestions(self, prefix: str, start: int = 0) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for path, fn in self._command_candidates(prefix):
            meta = fn._cli_meta
            detail = DETAILS.get(path, meta["desc"])
            out.append({
                "usage": meta["usage"],
                "desc": meta["desc"],
                "insert": "/" + path + " ",
                "start": str(start),
                "detail": detail,
            })
        return out

    def _help_suggestions(self, prefix: str, start: int) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for path, fn in self._command_candidates(prefix):
            meta = fn._cli_meta
            out.append({
                "usage": "/help " + path,
                "desc": meta["desc"],
                "insert": path + " ",
                "start": str(start),
                "detail": DETAILS.get(path, meta["usage"]),
            })
        return out

    def _set_key_hint(self, key: str, start: int, insert: bool = True,
                      command: str = "set") -> dict[str, str]:
        kind, desc = SETTABLE[key]
        value = config.get(key, "")
        shown = "****" if "api_key" in key and value else str(value)
        return {
            "usage": "/" + command + " " + key + " <" + kind + ">",
            "desc": desc + " · 当前 " + _shorten(shown, 20, 1),
            "insert": (key + " ") if insert else "",
            "start": str(start),
            "detail": "示例 /" + command + " " + key + " " + self._example_value(kind),
        }

    @staticmethod
    def _match_set_key(token: str, keys: list[str]) -> str:
        needle = token.lower()
        for key in keys:
            if key.lower() == needle or key.lower().split(".")[-1] == needle:
                return key
        return ""

    def _set_suggestions(self, prefix: str, start: int,
                         keys: list[str] | None = None,
                         command: str = "set") -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        needle = prefix.lower()
        for key in keys or list(SETTABLE):
            lowered = key.lower()
            # 既支持 ai.temperature，也支持只输入 temperature / pro 等片段
            if needle and not (lowered.startswith(needle)
                               or any(part.startswith(needle) for part in lowered.split("."))):
                continue
            out.append(self._set_key_hint(key, start, command=command))
        return out

    def _subcommand_suggestions(self, cmd: str, prefix: str,
                                start: int) -> list[dict[str, str]]:
        fn = COMMANDS.get(cmd)
        meta = getattr(fn, "_cli_meta", None)
        detail = DETAILS.get(cmd, meta["desc"] if meta else "")
        out: list[dict[str, str]] = []
        for sub, desc in SUBCOMMANDS.get(cmd, []):
            if not sub.startswith(prefix.lower()):
                continue
            out.append({
                "usage": "/" + cmd + " " + sub,
                "desc": desc,
                "insert": sub + " ",
                "start": str(start),
                "detail": detail,
            })
        return out

    def suggestions(self, buf: str) -> list[dict[str, str]]:
        """根据当前输入返回提示项：usage / desc / insert / start / detail。"""

        if not buf.startswith("/"):
            return []
        body = buf[1:]
        spans = list(re.finditer(r"\S+", body))
        if not spans:
            return self._command_suggestions("")

        first = spans[0]
        cmd = first.group(0).lower()
        if first.end() == len(body):  # 仍在输入命令本身
            return self._command_suggestions(cmd)

        after = body[first.end():]
        active = list(re.finditer(r"\S+", after))
        if after and not after[-1].isspace() and active:
            token = active[-1]
            prefix = token.group(0)
            start = 1 + first.end() + token.start()
        else:
            prefix = ""
            start = len(buf)
        completed = active[-1].group(0).lower() if active else ""

        trailing_space = after.endswith((" ", "\t"))
        if cmd == "set":
            if trailing_space and completed:
                key = self._match_set_key(completed, list(SETTABLE))
                if key:
                    return [self._set_key_hint(key, len(buf), insert=False)]
            return self._set_suggestions(prefix, start)
        if cmd == "help":
            return self._help_suggestions(prefix, start)
        if cmd == "websearch":
            keys = [key for key in SETTABLE if key.startswith("web_search.")]
            if trailing_space and completed and completed != "set":
                key = self._match_set_key(completed, keys)
                if key:
                    return [self._set_key_hint(key, len(buf), insert=False, command="websearch set")]
            if prefix.lower() == "set":  # 正在输入 /websearch set
                return self._set_suggestions("", start, keys, command="websearch set")
            return self._set_suggestions(prefix, start, keys, command="websearch set")
        if cmd in SUBCOMMANDS:
            subs = dict(SUBCOMMANDS[cmd])
            if trailing_space and completed in subs:
                fn = COMMANDS.get(cmd)
                meta = getattr(fn, "_cli_meta", None)
                return [{
                    "usage": "/" + cmd + " " + completed,
                    "desc": subs[completed] or DETAILS.get(cmd, meta["desc"] if meta else cmd),
                    "insert": "",
                    "start": str(len(buf)),
                    "detail": DETAILS.get(cmd, ""),
                }]
            return self._subcommand_suggestions(cmd, prefix, start)

        fn = COMMANDS.get(cmd)
        if fn is None:
            return self._command_suggestions(cmd)
        meta = fn._cli_meta
        detail = DETAILS.get(cmd, meta["desc"])
        return [{
            "usage": meta["usage"],
            "desc": detail,
            "insert": "",
            "start": str(len(buf)),
            "detail": detail if detail != meta["desc"] else "",
        }]


# --------------------------------------------------------------------------- #
# CLI 主体
# --------------------------------------------------------------------------- #


class CLI:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.running = True
        self.conv: dict | None = None
        self.mode = args.mode or "normal"
        self.forced_skills: list[str] | None = None
        self.last_raw = ""
        self.interrupted = False
        self.answer_stream = LineRenderer("answer")
        self.think_stream = LineRenderer("think")
        self._think_started = False
        self._tool_ids: list[tuple[str, str]] = []
        self._turn_calls: list[dict] = []
        self._turn_results: list[dict] = []
        self.last_changes: list[dict] = []
        self.history: list[str] = []
        suggestions = None if os.environ.get("CLI_NO_SUGGEST") else CommandHints().suggestions
        self._reader = TUIInput(self.history, suggest=suggestions, color=USE_COLOR)
        self._cmds = {path: getattr(self, fn.__name__) for path, fn in COMMANDS.items()}
        # 守护进程连接：任务由它执行，CLI 只连接与渲染
        self.daemon: Any = None
        self._events: queue.Queue = queue.Queue()
        self.active_cid = ""
        self.remote_active = False
        self._remote_questions: dict[str, dict] = {}

    # ---- 基础工具 --------------------------------------------------------- #

    def run_async(self, coro: Any) -> Any:
        return self.loop.run_until_complete(coro)

    def ask(self, prompt: str, default: str = "") -> str:
        return self._reader.ask(prompt, default)

    def ask_password(self, prompt: str) -> str:
        return self._reader.ask_password(prompt)

    def ask_multiline(self, label: str) -> str:
        print(dim(label + "（单独一行输入 \"\"\" 或 . 结束）"))
        return self._reader.read_multiline(paint("│ ", Ansi.DIM))

    def error(self, message: Any) -> None:
        print(red("✗ " + str(message)))

    def ok(self, message: Any) -> None:
        print(green("✓ " + str(message)))

    def note(self, message: Any) -> None:
        print(dim("  " + str(message)))

    # ---- 启动 / 退出 ------------------------------------------------------ #

    def _connect_daemon(self) -> None:
        """确保守护进程在运行，并以本地凭据建立 WebSocket 连接。"""
        import daemon
        import daemon_client

        daemon.ensure_started()
        token = daemon.read_token()
        if not token:
            raise RuntimeError("守护进程凭据缺失，请重新启动守护进程")
        self.daemon = daemon_client.DaemonClient(
            daemon.ws_url(), token, on_event=self._events.put)
        self.daemon.connect()
        print(dim("  " + "─" * 54))
        print("  " + dim("守护进程") + " " + green("已连接") + dim(" · 退出 CLI 不会中断任务"))

    def startup(self) -> None:
        try:
            self._connect_daemon()
        except Exception as exc:  # noqa: BLE001
            self.error("无法连接守护进程: {0}".format(exc))
            raise
        try:
            from tools import loader as tool_loader

            tool_loader.refresh()
        except Exception as exc:  # noqa: BLE001
            self.error("工具扫描失败: {0}".format(exc))

        provider, model = self.current_selection()
        print()
        print(bold(cyan("  Agents CLI ")) + dim("· 本地智能体工作台"))
        print(dim("  " + "─" * 54))
        print("  " + dim("模型") + "  " + (green(model) if model else yellow("（未选择，请用 /model 选择）")))
        print("  " + dim("提供商") + " " + (cyan(provider) if provider else yellow("（未配置，请用 /provider add）")))
        print("  " + dim("模式") + "  " + (yellow("极简") if self.mode == "minimal" else "标准"))
        print("  " + dim("工作区") + " " + str(config.workspace_dir()))
        print("  " + dim("帮助") + "  输入 " + bold("/help") + " 查看命令，" + bold("/exit") + " 退出")
        print("  " + dim("对话") + "  首次发言自动新建，" + bold("/list") + " 查看历史，" + bold("/open") + " 继续")
        print("  " + dim("输入") + "  " + bold("Tab") + " 补全 / " + bold("↑↓") + " 选择 / " +
              bold('"""') + " 回车写多行")
        print()

        if self.args.conversation:
            conv = conversation_store.get(self.args.conversation)
            if conv:
                self.conv = conv
                self.ok("已打开对话: {0}".format(conv.get("title", "")))
            else:
                self.error("未找到对话: " + self.args.conversation)

        # 启动时若守护进程有正在运行的任务，提示用户可接管；
        # 若打开的对话恰好有运行中任务，直接附加接管显示
        try:
            running = self.daemon.call("conversations.list", {}, timeout=5).get("running") or {}
        except Exception:  # noqa: BLE001
            running = {}
        if running:
            titles = []
            for rid in list(running):
                conv = conversation_store.get(rid)
                titles.append(str((conv or {}).get("title") or rid))
            self.note("守护进程有 {0} 个任务在运行（{1}）；/open 可接管显示，/stop 可停止".format(
                len(running), "、".join(titles[:5])))
        if self.conv and str(self.conv.get("id") or "") in running:
            cid = str(self.conv["id"])
            try:
                att = self.daemon.call("chat.attach", {"conversation_id": cid}, timeout=10)
            except Exception:  # noqa: BLE001
                att = None
            if att and att.get("running"):
                session = str((att.get("running_tasks") or {}).get(cid, {}).get("session_id") or "")
                self.note("该对话有任务在运行{0}，已接管显示；/stop 可停止".format(
                    " (" + session + ")" if session else ""))
                self.active_cid = cid
                self.remote_active = True
                self._remote_questions.clear()
                self._watch_running(cid, att)

    def shutdown(self) -> None:
        # 只断开客户端连接；守护进程里的任务继续执行
        if self.daemon is not None:
            self.daemon.close()
        try:
            import interaction

            interaction.cancel_all("CLI 已退出")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.loop.close()
        except Exception:  # noqa: BLE001
            pass
        print(dim("再见。"))

    def current_selection(self) -> tuple[str, str]:
        pid = config.get("ai.active_provider_id", "") or ""
        model = config.get("ai.active_model", "") or ""
        name = ""
        for item in config.get("providers", []) or []:
            if item.get("id") == pid:
                name = str(item.get("name") or pid)
                break
        if self.args.provider:
            pid = self.args.provider
        if self.args.model:
            model = self.args.model
        if not model and not self.args.model:
            for item in config.get("providers", []) or []:
                if item.get("id") == pid and item.get("default_model"):
                    model = str(item["default_model"])
                    break
        return name or pid, model

    def new_conversation(self, title: str = "新对话", quiet: bool = False) -> None:
        self.conv = conversation_store.create(
            title=title or "新对话",
            workspace=str(config.get("server.workspace", ".") or "."),
        )
        if not quiet:
            self.ok("新对话已创建: {0}".format(self.conv.get("title")))

    # ---- 主循环 ----------------------------------------------------------- #

    def run(self) -> None:
        while self.running:
            try:
                label = paint("❯ ", Ansi.BOLD, Ansi.CYAN)
                info = config.get("ai.active_model", "")
                if info:
                    label += dim("[" + str(info) + "] ")
                line = self._reader.read(label)
            except EOFError:
                print()
                break
            except KeyboardInterrupt:
                print()
                self.note("按 /exit 退出，或继续输入。")
                continue
            stripped = line.strip()
            if not stripped:
                continue
            try:
                self.dispatch(stripped)
            except (EOFError, KeyboardInterrupt):
                print()
                self.note("已中断当前操作。")
            except SystemExit:
                break
            except Exception as exc:  # noqa: BLE001
                self.error(str(exc))

    def dispatch(self, line: str) -> None:
        if not line.startswith("/"):
            self.chat(line)
            return
        # 不做 shell 风格的引号剥离：JSON 参数（如 ["a","b"]）才能原样传入
        parts = line[1:].split()
        if not parts:
            self.cmd_help([])
            return
        for count in range(len(parts), 0, -1):
            key = " ".join(parts[:count]).lower()
            handler = self._cmds.get(key)
            if handler is None:
                continue
            result = handler(parts[count:])
            if asyncio.iscoroutine(result):
                self.run_async(result)
            return
        prefix = parts[0].lower()
        matches = [(path, fn) for path, fn in COMMANDS.items() if path.startswith(prefix)]
        if matches:
            print(dim("  相似命令："))
            for path, fn in sorted(matches):
                meta = fn._cli_meta
                print("  " + cyan(meta["usage"]) + "  " + dim(DETAILS.get(path, meta["desc"])))
            return
        self.error("未知命令 /{0}，输入 /help 查看可用命令。".format(parts[0]))

    # ---- 对话 ------------------------------------------------------------- #

    def chat(self, message: str) -> None:
        cleaned, extracted = extract_skills(message)
        if cleaned:
            message = cleaned
        skills = self.forced_skills if self.forced_skills is not None else extracted
        if not message.strip():
            self.error("消息不能为空")
            return
        if self.daemon is None or not self.daemon.connected:
            self.error("未连接守护进程，无法提交任务")
            return

        conv = self.conv
        if conv is None:
            conv = conversation_store.create(title=message[:24], workspace=str(config.get("server.workspace", ".") or "."))
            self.conv = conv
        if conv.get("title") == "新对话" and not conv.get("messages"):
            conv["title"] = message[:24]

        provider_id = str(self.args.provider or config.get("ai.active_provider_id", "") or "")
        model = str(self.args.model or config.get("ai.active_model", "") or "")
        if not model and not self.args.model:
            for item in config.get("providers", []) or []:
                if item.get("id") == provider_id and item.get("default_model"):
                    model = str(item["default_model"])
                    break

        self.answer_stream = LineRenderer("answer")
        self.think_stream = LineRenderer("think")
        self._think_started = False
        self.interrupted = False
        self._tool_ids = []
        self._turn_calls = []
        self._turn_results = []
        self.last_changes = []
        self.last_raw = ""

        # 清掉上一轮残留事件，避免串到本轮
        while not self._events.empty():
            try:
                self._events.get_nowait()
            except queue.Empty:
                break

        cid = str(conv.get("id") or "")

        # 若该对话已有任务在运行（例如退出 CLI/WebUI 后重新进入），
        # 先接管显示；本条消息等任务结束后再提交，不再被静默丢弃。
        try:
            att = self.daemon.call("chat.attach", {"conversation_id": cid}, timeout=10)
        except Exception:  # noqa: BLE001
            att = None
        if att and att.get("running"):
            session = str((att.get("running_tasks") or {}).get(cid, {}).get("session_id") or "")
            self.note("该对话已有任务在运行{0}，已接管显示；本条消息会等待其结束后提交；"
                      "Ctrl+C 或 /stop 将取消提交".format(" (" + session + ")" if session else ""))
            status = self._watch_running(cid, att)
            if status in ("stopped", "detached"):
                self.note("本条消息未提交，请重新输入。")
                return
            refreshed = conversation_store.get(cid)
            if refreshed:
                conv = refreshed
                self.conv = refreshed

        self._submit_chat(message, skills, conv, provider_id, model)

    def _submit_chat(self, message: str, skills: list[str] | None, conv: dict,
                     provider_id: str, model: str) -> None:
        """把消息提交给守护进程，并渲染到本轮结束。"""
        cid = str(conv.get("id") or "")
        workspace = str(conv.get("workspace") or config.get("server.workspace", ".") or ".")

        self.active_cid = cid
        self.remote_active = True
        self._remote_questions.clear()
        while not self._events.empty():
            try:
                self._events.get_nowait()
            except queue.Empty:
                break

        try:
            ack = self.daemon.call("chat.send", {
                "message": message,
                "conversation_id": cid,
                "provider_id": provider_id,
                "model": model,
                "workspace": workspace,
                "skills": skills,
                "mode": self.mode,
            }, timeout=30)
        except Exception as exc:  # noqa: BLE001
            self.remote_active = False
            self.error("提交任务失败: {0}".format(exc))
            return
        session_id = str((ack or {}).get("session_id") or "")
        if session_id:
            self.note("任务已提交守护进程 (session {0})，可随时 /exit，任务不会中断".format(session_id))
        else:
            self.note("任务已提交守护进程，可随时 /exit，任务不会中断")

        # 渲染事件直到本轮结束；Ctrl+C 只退出显示，不取消守护进程里的任务
        self._watch_running(cid, None)

    def _watch_running(self, cid: str, attach: dict | None) -> str:
        """监听守护进程里运行中的任务事件，渲染到结束并返回结束状态。

        返回 ``end`` / ``error`` / ``stopped`` / ``detached``。attach 非空时先
        回放缓冲事件；已回答的提问不再重复询问，只恢复仍挂起的提问。
        """
        status = "detached"
        pending = [q for q in (attach or {}).get("pending_questions") or []
                   if not str(q.get("conversation_id") or "") or
                   str(q.get("conversation_id")) == cid]
        pending_ids = {str(q.get("id") or "") for q in pending}
        events = (attach.get("events") or []) if attach else []

        if attach:
            for ev in events:
                kind = str(ev.get("event") or "")
                if kind == "chat.start":
                    continue  # 守护进程的生命周期标记；运行时自身的 start 事件才用于渲染
                if kind == "question":
                    qid = str((ev.get("question") or {}).get("id") or "")
                    if qid and qid not in pending_ids:
                        continue  # 已回答/已过期的问题，不再重复询问
                    self.handle_question(ev.get("question") or {})
                    continue
                if kind == "chat.stopped":
                    self.handle_event({"event": "stopped", "message": "任务已在守护进程被停止"})
                    status = "stopped"
                    break
                self.handle_event(dict(ev))
                if kind in ("end", "error"):
                    status = kind
                    break
            for q in pending:
                qid = str(q.get("id") or "")
                if not qid.startswith("q_"):
                    continue
                # attach 事件里没有的挂起问题（缓冲已溢出）单独补一个卡片
                if not any(str((e.get("question") or {}).get("id")) == qid for e in events):
                    self.handle_question(q)

        try:
            # 回放里已经出现结束事件时不再等待实时事件（可能刚好赶在 attach 之后结束）
            if status in ("end", "error", "stopped"):
                return status
            while True:
                try:
                    frame = self._events.get(timeout=0.25)
                except queue.Empty:
                    if not self.daemon.connected:
                        self.error("与守护进程断开，任务仍在后台运行；/open 可查看结果")
                        break
                    continue
                if frame.get("conversation_id") and frame["conversation_id"] != cid:
                    continue
                kind = str(frame.get("event") or "")
                ev = dict(frame)
                if kind == "chat.start":
                    continue  # 守护进程的生命周期标记；运行时自身的 start 事件才用于渲染
                elif kind == "chat.stopped":
                    ev = {"event": "stopped", "message": "任务已在守护进程被停止"}
                    status = "stopped"
                self.handle_event(ev)
                if kind in ("end", "error"):
                    status = kind
                    break
                if kind == "chat.stopped":
                    break
        except KeyboardInterrupt:
            print()
            self.note("已退出任务显示，任务仍在守护进程后台运行。")
        finally:
            self.remote_active = False
            self.active_cid = ""
            self.answer_stream.flush()
            self.think_stream.flush()
            refreshed = conversation_store.get(cid)
            if refreshed:
                self.conv = refreshed
            print()
        return status

    def handle_event(self, event: dict) -> None:
        kind = event.get("event", "")
        if kind == "start":
            self.think_stream.flush()
            self.answer_stream.flush()
            bits = [str(event.get("provider") or ""), str(event.get("model") or "")]
            if event.get("mode") == "minimal":
                bits.append("极简")
            if event.get("skills"):
                bits.append("技能:" + ",".join(str(s) for s in event["skills"]))
            print(dim("  ─ " + " · ".join(b for b in bits if b)))
        elif kind == "round":
            self.answer_stream.flush()
            self.note("第 {0} 轮".format(event.get("index")))
        elif kind == "thinking" and event.get("delta"):
            if not self._think_started:
                self.answer_stream.flush()
                print(dim("┊ 思考"))
                self._think_started = True
            self.think_stream.feed(str(event.get("content") or ""))
        elif kind == "thinking_done":
            self.think_stream.flush()
        elif kind == "delta":
            self.think_stream.flush()
            self.answer_stream.feed(str(event.get("content") or ""))
        elif kind == "message":
            self.answer_stream.flush()
            self.last_raw = str(event.get("raw") or "")
        elif kind == "tool_start":
            self.answer_stream.flush()
            self.think_stream.flush()
            name = str(event.get("tool") or "")
            call_id = str(event.get("tool_call_id") or "call_{0}".format(os.urandom(4).hex()))
            self._tool_ids.append((call_id, name))
            self._turn_calls.append({
                "id": call_id,
                "name": name,
                "arguments": event.get("arguments") or {},
            })
            args = json.dumps(event.get("arguments") or {}, ensure_ascii=False)
            print(magenta("  ⚙ " + name) + dim(" " + _shorten(args, 260, 2)))
        elif kind == "tool_end":
            self.answer_stream.flush()
            name = str(event.get("tool") or "")
            index = next((i for i, item in enumerate(self._tool_ids) if item[1] == name),
                         0 if self._tool_ids else -1)
            if index >= 0:
                call_id = self._tool_ids.pop(index)[0]
                self._turn_results.append({
                    "tool_call_id": call_id,
                    "output": str(event.get("output") or ""),
                })
            mark = green("✓") if event.get("ok") else red("✗")
            print(mark + " " + dim(_shorten(event.get("output") or "", 900, 8)))
        elif kind == "changes":
            changes = event.get("changes") or []
            if changes:
                self.last_changes = changes
                self.note("文件变更 {0} 处（/changes 查看）".format(len(changes)))
        elif kind == "question":
            self.answer_stream.flush()
            self.think_stream.flush()
            self.handle_question(event.get("question") or {})
        elif kind == "parse_error":
            self.error("工具调用 JSON 解析失败: {0}".format(event.get("error") or ""))
        elif kind == "error":
            self.error(event.get("message") or "未知错误")
        elif kind == "fallback":
            self.note(yellow(str(event.get("message") or "")))
        elif kind == "model_switched":
            self.note(yellow("模型 {0} 因 {1} 切换到 {2}".format(
                event.get("from") or "", event.get("reason") or "请求失败",
                event.get("to") or "")))
        elif kind == "limit":
            self.note(yellow(str(event.get("message") or "")))
        elif kind == "stopped":
            self.note(str(event.get("message") or "任务已结束"))
        elif kind == "round_done":
            self.note(dim("已用时 {0:.1f}s · 累计工具调用 {1} 次".format(
                int(event.get("elapsed_ms") or 0) / 1000.0, int(event.get("calls") or 0))))
        elif kind == "end":
            self.answer_stream.flush()
            self.think_stream.flush()
            reason = str(event.get("reason") or "")
            elapsed = int(event.get("elapsed_ms") or 0) / 1000.0
            suffix = "" if not event.get("detail") else "（" + str(event["detail"]) + "）"
            print(dim("  ─ 完成: {0}{1} · {2:.1f}s · 工具 {3} 次".format(
                reason, suffix, elapsed, int(event.get("calls") or 0))))

    def handle_question(self, question: dict) -> None:
        import interaction

        qid = str(question.get("id") or "")
        if self.remote_active and qid:
            self._remote_questions[qid] = question
        options = question.get("options") or []
        print()
        print(yellow(bold("❓ " + str(question.get("question") or "请确认"))))
        for index, option in enumerate(options, 1):
            label = str(option.get("label") or "")
            detail = str(option.get("description") or "")
            print("  " + cyan("{0}.".format(index)) + " " + label + (dim(" — " + detail) if detail else ""))
        multi = bool(question.get("multi_select"))
        hint = "（多选请用逗号分隔）" if multi else ""
        raw = self.ask(paint("  选择 > ", Ansi.BOLD, Ansi.YELLOW))
        if multi:
            tokens = re.split(r"[,，\s]+", raw) if raw else ["1"]
            chosen: list[str] = []
            for token in tokens:
                if not token:
                    continue
                if token.isdigit() and 1 <= int(token) <= len(options):
                    chosen.append(str(options[int(token) - 1].get("label") or ""))
                else:
                    chosen.append(token)
            answer: Any = chosen
        else:
            if not raw and options:
                answer = str(options[0].get("label") or "")
            elif raw.isdigit() and 1 <= int(raw) <= len(options):
                answer = str(options[int(raw) - 1].get("label") or "")
            else:
                answer = raw
        if qid:
            if self.remote_active and self.daemon is not None:
                try:
                    self.daemon.call("question.answer", {"qid": qid, "answer": answer}, timeout=15)
                except Exception as exc:  # noqa: BLE001
                    self.error("回答发送失败: {0}".format(exc))
            else:
                interaction.resolve(qid, answer)
            self._remote_questions.pop(qid, None)
        print(dim("  已回答: {0}".format(answer)))

    # ---- 会话 ------------------------------------------------------------- #

    @command("help", "/help [命令]", "显示命令帮助", "帮助")
    def cmd_help(self, rest: list[str]) -> None:
        if rest:
            key = " ".join(rest).lower()
            exact = COMMANDS.get(key)
            if exact:
                meta = exact._cli_meta
                print(bold(cyan(meta["usage"])))
                print("  " + meta["desc"])
                detail = DETAILS.get(key, "")
                if detail:
                    print(dim("  " + detail))
                return
            matches = [(p, f) for p, f in COMMANDS.items() if p.startswith(key)]
            if not matches:
                self.error("没有匹配的命令")
                return
            for path, fn in sorted(matches):
                print(bold(cyan(fn._cli_meta["usage"])) + "  " + dim(fn._cli_meta["desc"]))
            return
        groups: dict[str, list[Callable]] = {}
        for fn in COMMANDS.values():
            groups.setdefault(fn._cli_meta["group"], []).append(fn)
        for group in sorted(groups):
            section(group)
            for fn in sorted(groups[group], key=lambda f: f._cli_meta["path"]):
                meta = fn._cli_meta
                print("  " + cyan(meta["usage"]) + "  " + dim(meta["desc"]))

    @command("exit", "/exit", "退出 CLI", "帮助")
    def cmd_exit(self, rest: list[str]) -> None:
        self.running = False

    @command("quit", "/quit", "退出 CLI（同 /exit）", "帮助")
    def cmd_quit(self, rest: list[str]) -> None:
        self.running = False

    @command("clear", "/clear", "清屏", "帮助")
    def cmd_clear(self, rest: list[str]) -> None:
        from prompt_toolkit.shortcuts import clear

        clear()

    @command("new", "/new [标题]", "新建对话", "会话")
    def cmd_new(self, rest: list[str]) -> None:
        self.new_conversation(" ".join(rest) or "新对话")

    @command("list", "/list", "列出所有对话", "会话")
    def cmd_list(self, rest: list[str]) -> None:
        items = conversation_store.list_conversations()
        # 向守护进程查询运行中的任务（conversations.list 的 running 字段）
        running: set[str] = set()
        if self.daemon is not None and self.daemon.connected:
            try:
                res = self.daemon.call("conversations.list", {}, timeout=5)
                running = set((res or {}).get("running") or {})
            except Exception:  # noqa: BLE001
                pass
        if not items:
            self.note("暂无对话")
            return
        current = (self.conv or {}).get("id", "")
        rows = []
        for index, item in enumerate(items, 1):
            mark = green("*") if item["id"] == current else " "
            row = [mark, str(index), item.get("title", ""), item.get("id", ""),
                   item.get("message_count", 0), item.get("updated_at", "")]
            if item["id"] in running:
                row.insert(4, yellow("运行中"))
            rows.append(row)
        header = ["", "#", "标题", "ID", "状态", "消息", "更新时间"] if running else ["", "#", "标题", "ID", "消息", "更新时间"]
        table(header, rows)
        if running:
            self.note("运行中的对话可用 /open <序号> 接管显示，/stop 可停止")

    @command("open", "/open <序号|ID>", "打开已有对话", "会话")
    def cmd_open(self, rest: list[str]) -> None:
        items = conversation_store.list_conversations()
        if not items:
            self.error("暂无对话")
            return
        cid = _resolve_index(rest, items)
        conv = conversation_store.get(cid)
        if not conv:
            self.error("对话不存在")
            return
        self.conv = conv
        self.last_raw = ""
        self.ok("已打开: {0}（{1} 条消息）".format(conv.get("title"), len(conv.get("messages") or [])))
        # 若该对话有任务在守护进程中运行：回放缓冲事件并接管显示，/stop 可停止
        if self.daemon is not None and self.daemon.connected:
            try:
                att = self.daemon.call("chat.attach", {"conversation_id": cid}, timeout=10)
            except Exception:  # noqa: BLE001
                att = None
            if att and att.get("running"):
                session = str((att.get("running_tasks") or {}).get(cid, {}).get("session_id") or "")
                self.note("该对话有任务在运行{0}，已接管显示；/stop 可停止".format(
                    " (" + session + ")" if session else ""))
                self.active_cid = cid
                self.remote_active = True
                self._remote_questions.clear()
                self._watch_running(cid, att)

    @command("close", "/close", "关闭当前对话（下次发言新建）", "会话")
    def cmd_close(self, rest: list[str]) -> None:
        self.conv = None
        self.ok("已关闭当前对话")

    @command("title", "/title <新标题>", "重命名当前对话", "会话")
    def cmd_title(self, rest: list[str]) -> None:
        if not self.conv:
            self.error("当前没有对话")
            return
        title = " ".join(rest).strip()
        if not title:
            self.error("请提供新标题")
            return
        conv = conversation_store.update(self.conv["id"], title=title)
        if conv is None:
            self.error("对话已不存在")
            return
        self.conv = conv
        self.ok("标题已更新: " + title)

    @command("delete", "/delete <序号|ID>", "删除对话", "会话")
    def cmd_delete(self, rest: list[str]) -> None:
        items = conversation_store.list_conversations()
        cid = _resolve_index(rest, items)
        if not conversation_store.delete(cid):
            self.error("删除失败")
            return
        if (self.conv or {}).get("id") == cid:
            self.conv = None
        self.ok("已删除: " + cid)

    @command("history", "/history [条数]", "查看当前对话消息", "会话")
    def cmd_history(self, rest: list[str]) -> None:
        if not self.conv:
            self.error("当前没有对话")
            return
        messages = self.conv.get("messages") or []
        count = int(rest[0]) if rest and rest[0].isdigit() else 20
        for index, msg in enumerate(messages[-count:], 1):
            role = msg.get("role")
            color = green if role == "user" else cyan
            print(bold(color("[用户] " if role == "user" else "[助手] ")) + _shorten(msg.get("content", ""), 1200, 12))
            if msg.get("tool_calls"):
                self.note(dim("工具调用: " + ", ".join(str(t.get("name")) for t in msg["tool_calls"])))
            print()

    @command("reset", "/reset", "清空当前对话消息（保留对话）", "会话")
    def cmd_reset(self, rest: list[str]) -> None:
        if not self.conv:
            self.error("当前没有对话")
            return
        # 守护进程可能刚写入新消息：在锁内基于最新内容清空，避免旧快照覆盖后台任务
        conv = conversation_store.update(self.conv["id"], messages=[])
        if conv is None:
            self.error("对话已不存在")
            return
        self.conv = conv
        self.ok("当前对话消息已清空")

    @command("show", "/show", "重新显示最近一次回复", "会话")
    def cmd_show(self, rest: list[str]) -> None:
        if not self.last_raw:
            self.error("暂无可显示的回复")
            return
        LineRenderer("answer").print_block(self.last_raw)

    @command("changes", "/changes", "查看最近一轮的文件变更", "会话")
    def cmd_changes(self, rest: list[str]) -> None:
        if not self.last_changes:
            self.note("暂无文件变更记录")
            return
        for item in self.last_changes:
            action = str(item.get("action") or "").lower()
            mark = {"add": green("新建"), "create": green("新建"), "modify": yellow("修改"),
                    "delete": red("删除")}.get(action, cyan(action or "变更"))
            head = "{0} {1}".format(mark, item.get("path", ""))
            adds = int(item.get("additions") or 0)
            dels = int(item.get("deletions") or 0)
            if adds or dels:
                head += "  " + green("+{0}".format(adds)) + " " + red("-{0}".format(dels))
            print(head)
            diff = str(item.get("diff") or "")
            if diff:
                for line in diff.splitlines()[:80]:
                    if line.startswith("+") and not line.startswith("+++"):
                        print(paint(line, Ansi.GREEN))
                    elif line.startswith("-") and not line.startswith("---"):
                        print(paint(line, Ansi.RED))
                    elif line.startswith("@@"):
                        print(paint(line, Ansi.CYAN))
                    else:
                        print(dim(line))

    @command("health", "/health", "查看服务与工具状态", "帮助")
    def cmd_health(self, rest: list[str]) -> None:
        from tools import loader as tool_loader

        print("  工作区 : " + str(config.workspace_dir()))
        print("  工具数 : " + str(len(tool_loader.registry())))
        print("  配置文件: " + str(config.CONFIG_PATH))
        print("  提供商 : " + str(len(config.get("providers", []) or [])))

    @command("wizard", "/wizard", "交互式初始配置向导", "设置")
    def cmd_wizard(self, rest: list[str]) -> None:
        self.note("以下步骤与 Web 首次使用向导一致，随时可用 /provider /model /set 单独修改。")
        name = self.ask(cyan("1/5 提供商名称: "))
        base_url = self.ask(cyan("     Base URL: "))
        if not name or not base_url:
            self.error("名称与 Base URL 必填，已中止")
            return
        api_key = self.ask_password(paint("2/5 API Key: ", Ansi.YELLOW))
        headers_raw = self.ask(cyan("     自定义 Headers（JSON，可留空）: "), "{}")
        try:
            headers = json.loads(headers_raw) if headers_raw else {}
        except json.JSONDecodeError as exc:
            self.error("Headers JSON 解析失败: {0}".format(exc))
            return
        provider = {
            "id": "prov_" + os.urandom(4).hex(),
            "name": name,
            "type": "openai",
            "base_url": base_url,
            "api_key": api_key,
            "models": [],
            "default_model": "",
            "headers": headers,
        }

        def _add(cfg: dict) -> None:
            cfg.setdefault("providers", []).append(provider)
            cfg["ai"]["active_provider_id"] = provider["id"]

        config.update(_add)
        self.ok("提供商已保存")

        if self.ask(cyan("3/5 获取模型列表？[Y/n]: "), "y").lower() in ("y", "yes", "是"):
            self.cmd_models(["fetch", provider["id"]])
        models = next((p.get("models") or [] for p in config.get("providers", []) if p.get("id") == provider["id"]), [])
        if not models:
            self.note("未获取到模型，可稍后用 /models fetch 再试。")
            return
        table(["#", "模型"], [[str(i), str(m.get("id") or m.get("name"))] for i, m in enumerate(models, 1)])
        choice = self.ask(cyan("4/5 选择默认模型（序号或名称）: "), "1")
        model = ""
        if choice.isdigit() and 1 <= int(choice) <= len(models):
            model = str(models[int(choice) - 1].get("id") or models[int(choice) - 1].get("name"))
        elif choice in [str(m.get("id") or m.get("name")) for m in models]:
            model = choice
        if not model:
            self.error("模型选择无效，可稍后用 /model 选择")
            return
        self.cmd_use([provider["id"], model])

        limits = config.get("tool_limits", {}) or {}
        if self.ask(cyan("5/5 启用工具调用限制？[Y/n]: "), "y").lower() in ("y", "yes", "是"):
            limits["enabled"] = True
            for key, default in (("max_calls_per_round", 10), ("max_total_calls", 60), ("max_rounds", 25)):
                raw = self.ask(cyan("     {0} [{1}]: ".format(key, default)), str(default))
                try:
                    limits[key] = int(raw)
                except ValueError:
                    self.note("输入无效，保留默认值 {0}".format(default))
            denied = self.ask(cyan("     禁用工具（逗号分隔，可留空）: "))
            if denied:
                limits["denied_tools"] = [x.strip() for x in re.split(r"[,，\s]+", denied) if x.strip()]
        else:
            limits["enabled"] = False
        config.set_value("tool_limits", limits)
        self.ok("初始配置完成，输入一句话开始对话吧。")

    # ---- 聊天控制 --------------------------------------------------------- #

    @command("mode", "/mode normal|minimal", "切换对话模式", "聊天")
    def cmd_mode(self, rest: list[str]) -> None:
        value = (rest[0] if rest else "").lower()
        if value not in ("normal", "minimal", "标准", "极简"):
            self.error("用法: /mode normal|minimal")
            return
        self.mode = "minimal" if value in ("minimal", "极简") else "normal"
        self.ok("当前模式: " + ("极简" if self.mode == "minimal" else "标准"))

    @command("minimal", "/minimal", "开关极简模式", "聊天")
    def cmd_minimal(self, rest: list[str]) -> None:
        self.mode = "normal" if self.mode == "minimal" else "minimal"
        self.ok("当前模式: " + ("极简" if self.mode == "minimal" else "标准"))

    @command("skills", "/skills [list|doc|select|use]", "技能：列表 / 查看 / 预览 / 指定", "聊天")
    def cmd_skills(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "list").lower()
        if sub == "doc":
            if len(rest) < 2:
                self.error("用法: /skills doc <技能名>")
                return
            try:
                import skill_loader

                items = skill_loader.load_skills()
            except Exception as exc:  # noqa: BLE001
                self.error(str(exc))
                return
            match = next((s for s in items if str(s.get("name")) == rest[1]), None)
            if not match:
                self.error("技能不存在: " + rest[1])
                return
            print(bold(cyan(str(match.get("name")))))
            print(str(match.get("content") or match.get("body") or match.get("description") or ""))
            return
        if sub == "use":
            names = rest[1:]
            if not names or names[0].lower() in ("none", "auto", "clear"):
                self.forced_skills = None
                self.ok("已恢复自动选择技能")
            else:
                self.forced_skills = names
                self.ok("后续对话加载技能: " + ", ".join(names))
            return
        if sub == "select":
            text = " ".join(rest[1:]).strip()
            if not text:
                self.error("用法: /skills select <请求文本>")
                return

            async def _select() -> None:
                import skill_selector

                result = await skill_selector.select_skills(text)
                print(bold(cyan("选中技能: ")) + ", ".join(result.get("skills") or []) or "（无）")
                if result.get("note"):
                    self.note(result["note"])

            self.run_async(_select())
            return
        try:
            import skill_loader

            skills = skill_loader.load_skills()
        except Exception as exc:  # noqa: BLE001
            self.error("加载技能失败: {0}".format(exc))
            return
        if not skills:
            self.note("暂无技能")
            return
        rows = [[s.get("name", ""), _shorten(s.get("description", ""), 70, 1)] for s in skills]
        table(["名称", "说明"], rows)
        self.note("对话中输入 $技能名 可指定本轮技能，/skills use 可固定后续技能。")

    @command("answer", "/answer <回答>", "回答工具提出的确认问题", "聊天")
    def cmd_answer(self, rest: list[str]) -> None:
        import interaction

        if self.remote_active and self._remote_questions and self.daemon is not None:
            qid = next(iter(self._remote_questions))
            question = self._remote_questions[qid]
            answer = " ".join(rest)
            if not answer:
                self.error("请提供回答内容")
                return
            options = question.get("options") or []
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                answer = str(options[int(answer) - 1].get("label") or "")
            try:
                self.daemon.call("question.answer", {"qid": qid, "answer": answer}, timeout=15)
            except Exception as exc:  # noqa: BLE001
                self.error("回答发送失败: {0}".format(exc))
                return
            self._remote_questions.pop(qid, None)
            self.ok("已回答: " + str(answer))
            return
        pending = interaction.pending_questions()
        if not pending:
            self.error("当前没有待回答的问题")
            return
        answer = " ".join(rest)
        if not answer:
            self.error("请提供回答内容")
            return
        item = pending[0]
        options = item.get("options") or []
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            answer = str(options[int(answer) - 1].get("label") or "")
        interaction.resolve(item["id"], answer)
        self.ok("已回答: " + str(answer))

    @command("stop", "/stop", "中断当前生成", "聊天")
    def cmd_stop(self, rest: list[str]) -> None:
        import interaction

        if self.remote_active and self.active_cid and self.daemon is not None:
            try:
                result = self.daemon.call(
                    "chat.stop", {"conversation_id": self.active_cid}, timeout=15)
                if (result or {}).get("stopped"):
                    self.ok("已向守护进程发出停止信号")
                else:
                    self.note("任务已结束或未被停止")
            except Exception as exc:  # noqa: BLE001
                self.error("停止任务失败: {0}".format(exc))
            return
        self.interrupted = True
        interaction.cancel_all("/stop 中断")
        self.ok("已发出中断信号")

    # ---- 提供商与模型 ----------------------------------------------------- #

    def _find_provider(self, token: str) -> dict:
        items = config.get("providers", []) or []
        if not token:
            pid = config.get("ai.active_provider_id", "")
            for item in items:
                if item.get("id") == pid:
                    return item
            if items:
                return items[0]
            raise ValueError("尚未配置任何提供商")
        matches = [p for p in items if str(p.get("id")) == token or str(p.get("name")) == token
                   or str(p.get("id")).startswith(token) or str(p.get("name")).startswith(token)]
        if not matches:
            raise ValueError("未找到提供商: " + token)
        return matches[0]

    @command("providers", "/providers", "列出 AI 提供商", "模型")
    def cmd_providers(self, rest: list[str]) -> None:
        self.cmd_provider(["list"])

    @command("provider", "/provider list|add|edit|delete|select|test|info", "管理 AI 提供商", "模型")
    def cmd_provider(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "list").lower()
        items = config.get("providers", []) or []
        active = config.get("ai.active_provider_id", "")
        if sub in ("list", "ls"):
            if not items:
                self.error("尚未配置提供商，请用 /provider add 添加")
                return
            rows = []
            for item in items:
                mark = green("*") if item.get("id") == active else " "
                rows.append([mark, item.get("id", ""), item.get("name", ""), item.get("type", "openai"),
                             _shorten(item.get("base_url", ""), 48, 1), len(item.get("models") or [])])
            table(["", "ID", "名称", "类型", "Base URL", "模型数"], rows)
            self.note("当前模型: " + str(config.get("ai.active_model", "") or "（未选择）"))
            return
        if sub in ("add", "edit"):
            existing: dict | None = None
            if sub == "edit":
                existing = dict(self._find_provider(" ".join(rest[1:])))
                self.note("留空表示保持原值: {0}".format(existing.get("name")))
            name = self.ask(cyan("名称: "), str(existing.get("name") or "") if existing else "")
            base_url = self.ask(cyan("Base URL: "), str(existing.get("base_url") or "") if existing else "")
            if not name or not base_url:
                self.error("名称与 Base URL 必填")
                return
            ptype = self.ask(cyan("类型 [openai]: "), str(existing.get("type") or "openai") if existing else "openai")
            api_key = self.ask_password(paint("API Key（留空保持原值）: ", Ansi.YELLOW))
            default_model = self.ask(cyan("默认模型（可留空）: "),
                                     str(existing.get("default_model") or "") if existing else "")
            headers_raw = self.ask(cyan("自定义 Headers（JSON，可留空）: "),
                                   json.dumps(existing.get("headers") or {}, ensure_ascii=False) if existing else "{}")
            try:
                headers = json.loads(headers_raw) if headers_raw else {}
            except json.JSONDecodeError as exc:
                self.error("Headers JSON 解析失败: {0}".format(exc))
                return
            provider = {
                "id": str((existing or {}).get("id") or "prov_" + os.urandom(4).hex()),
                "name": name,
                "type": ptype,
                "base_url": base_url,
                "api_key": api_key or str((existing or {}).get("api_key") or ""),
                "models": list((existing or {}).get("models") or []),
                "default_model": default_model,
                "headers": headers,
            }
            for key in ("model_type_overrides", "models_updated_at"):
                if existing and key in existing:
                    provider[key] = existing[key]

            def _mutate(cfg: dict) -> None:
                target = next((p for p in cfg.setdefault("providers", []) if p.get("id") == provider["id"]), None)
                if target:
                    target.update(provider)
                else:
                    cfg["providers"].append(provider)
                if not cfg["ai"].get("active_provider_id"):
                    cfg["ai"]["active_provider_id"] = provider["id"]
                    if default_model:
                        cfg["ai"]["active_model"] = default_model

            config.update(_mutate)
            self.ok("已{0}提供商: {1} ({2})".format("更新" if existing else "添加", name, provider["id"]))
            self.note("可用 /models fetch 拉取模型列表，/model 选择模型。")
            return
        if sub == "delete":
            provider = self._find_provider(" ".join(rest[1:]))
            pid = provider.get("id", "")

            def _mutate(cfg: dict) -> None:
                cfg["providers"] = [p for p in cfg["providers"] if p.get("id") != pid]
                if cfg["ai"].get("active_provider_id") == pid:
                    cfg["ai"]["active_provider_id"] = (cfg["providers"][0]["id"] if cfg["providers"] else "")
                    cfg["ai"]["active_model"] = ""

            config.update(_mutate)
            self.ok("已删除: " + str(provider.get("name")))
            return
        if sub in ("select", "use"):
            provider = self._find_provider(" ".join(rest[1:]))
            pid = provider.get("id", "")
            config.update(lambda cfg: cfg["ai"].update({
                "active_provider_id": pid,
                "active_model": provider.get("default_model") or cfg["ai"].get("active_model", ""),
            }))
            self.ok("已切换提供商: " + str(provider.get("name")))
            return
        if sub == "test":
            provider = dict(self._find_provider(" ".join(rest[1:])))
            model = config.get("ai.active_model", "") or str(provider.get("default_model") or "")

            async def _test() -> None:
                import ai_client

                provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))
                try:
                    if model:
                        result = await ai_client.test_model_by_type(provider, model,
                                                                    ai_client.model_type_of(provider, model))
                        self.ok("{0}: {1} ({2}ms)".format(model, result.get("detail") or result.get("ok"),
                                                         result.get("elapsed_ms", 0)))
                    else:
                        result = await ai_client.test_provider(provider)
                        self.ok(str(result.get("detail") or result.get("ok")))
                except Exception as exc:  # noqa: BLE001
                    self.error("测试失败: {0}".format(exc))

            self.run_async(_test())
            return
        if sub == "info":
            provider = dict(self._find_provider(" ".join(rest[1:])))
            if provider.get("api_key"):
                key = str(provider["api_key"])
                provider["api_key"] = key[:4] + "*" * max(0, len(key) - 8) + key[-4:]
            print(json.dumps(provider, ensure_ascii=False, indent=2))
            return
        self.error("用法: /provider list|add|delete|select|test|info")

    @command("models", "/models [fetch [提供商]]", "列出 / 拉取模型", "模型")
    def cmd_models(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "list").lower()
        if sub == "fetch":
            provider = dict(self._find_provider(" ".join(rest[1:])))
            pid = provider.get("id", "")

            async def _fetch() -> None:
                import ai_client

                provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))
                try:
                    models = await ai_client.fetch_models(provider)
                except Exception as exc:  # noqa: BLE001
                    self.error("获取模型失败: {0}".format(exc))
                    return

                def _mutate(cfg: dict) -> None:
                    for item in cfg["providers"]:
                        if item.get("id") == pid:
                            item["base_url"] = provider["base_url"]
                            item["models"] = models
                            item["models_updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

                config.update(_mutate)
                self.ok("已获取 {0} 个模型".format(len(models)))

            self.run_async(_fetch())
            return
        if sub not in ("list", "ls"):
            provider = dict(self._find_provider(sub))
        else:
            provider = self._find_provider("")
        models = provider.get("models") or []
        if not models:
            self.error("该提供商暂无模型，请用 /models fetch 拉取")
            return
        active = config.get("ai.active_model", "")
        overrides = provider.get("model_type_overrides") or {}
        rows = []
        for index, item in enumerate(models, 1):
            mid = str(item.get("id") or item.get("name") or "")
            mtype = overrides.get(mid) or item.get("type") or ai_model_type(provider, mid)
            rows.append([green("*") if mid == active else " ", str(index), mid, mtype])
        table(["", "#", "模型", "类型"], rows)

    @command("model", "/model [名称] | type | test | invoke", "选择 / 测试 / 调用模型", "模型")
    def cmd_model(self, rest: list[str]) -> None:
        if not rest:
            self.cmd_models([])
            self.note("当前模型: " + str(config.get("ai.active_model", "") or "（未选择）"))
            return
        sub = rest[0].lower()
        if sub in ("type", "test", "invoke"):
            self.cmd_model_action(sub, rest[1:])
            return
        name = " ".join(rest)
        provider = self._find_provider("")
        pid = provider.get("id", "")

        def _mutate(cfg: dict) -> None:
            cfg["ai"]["active_model"] = name
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    item["default_model"] = name

        config.update(_mutate)
        self.ok("已选择模型: " + name)

    def cmd_model_action(self, action: str, rest: list[str]) -> None:
        import ai_client

        provider = dict(self._find_provider(""))
        pid = provider.get("id", "")
        name = rest[0] if rest else str(config.get("ai.active_model", "") or provider.get("default_model") or "")
        if not name:
            self.error("请提供模型名称")
            return
        if action == "type":
            mtype = rest[1] if len(rest) > 1 else ""
            if mtype and mtype not in ai_client.MODEL_TYPES:
                self.error("类型必须是: " + "/".join(ai_client.MODEL_TYPES))
                return

            def _mutate(cfg: dict) -> None:
                for item in cfg["providers"]:
                    if item.get("id") == pid:
                        overrides = item.setdefault("model_type_overrides", {})
                        if mtype:
                            overrides[name] = mtype
                        else:
                            overrides.pop(name, None)

            config.update(_mutate)
            self.ok("模型 {0} 类型: {1}".format(name, mtype or ai_client.detect_model_type(name)))
            return
        if action == "test":
            provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))

            async def _test() -> None:
                try:
                    result = await ai_client.test_model_by_type(provider, name, ai_client.model_type_of(provider, name))
                    self.ok("{0}: {1} ({2}ms)".format(name, result.get("detail") or result.get("ok"),
                                                     result.get("elapsed_ms", 0)))
                except Exception as exc:  # noqa: BLE001
                    self.error("测试失败: {0}".format(exc))

            self.run_async(_test())
            return
        if action == "invoke":
            text = " ".join(rest[1:]).strip()
            if not text:
                text = self.ask_multiline("输入调用内容")
            if not text:
                self.error("内容不能为空")
                return

            async def _invoke() -> None:
                provider["base_url"] = ai_client.normalize_base_url(provider.get("base_url", ""))
                try:
                    result = await ai_client.model_inference(provider, name, ai_client.model_type_of(provider, name),
                                                             {"prompt": text})
                    payload = result.get("result")
                    if isinstance(payload, dict):
                        payload.pop("audio_bytes", None)
                    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))
                except Exception as exc:  # noqa: BLE001
                    self.error("调用失败: {0}".format(exc))

            self.run_async(_invoke())

    @command("use", "/use <提供商> <模型>", "一次切换提供商与模型", "模型")
    def cmd_use(self, rest: list[str]) -> None:
        if len(rest) < 2:
            self.error("用法: /use <提供商 ID 或名称> <模型>")
            return
        provider = self._find_provider(rest[0])
        model = " ".join(rest[1:])
        pid = provider.get("id", "")

        def _mutate(cfg: dict) -> None:
            cfg["ai"]["active_provider_id"] = pid
            cfg["ai"]["active_model"] = model
            for item in cfg["providers"]:
                if item.get("id") == pid:
                    item["default_model"] = model

        config.update(_mutate)
        self.ok("已切换: {0} / {1}".format(provider.get("name"), model))

    # ---- 配置 ------------------------------------------------------------- #

    @command("settings", "/settings", "查看全部配置概览", "设置")
    def cmd_settings(self, rest: list[str]) -> None:
        cfg = config.load()
        section("服务 / 认证")
        print("  工作区 : " + str(cfg["server"].get("workspace")))
        print("  地址   : {0}:{1}".format(cfg["server"].get("host"), cfg["server"].get("port")))
        print("  认证   : {0}（用户 {1}，setup_done={2}）".format(
            cfg["auth"].get("enabled"), cfg["auth"].get("username"), cfg["auth"].get("setup_done")))
        section("AI")
        for key in ("active_provider_id", "active_model", "max_tokens", "temperature", "timeout",
                    "use_function_calling"):
            print("  {0:<22} {1}".format(key, cfg["ai"].get(key)))
        section("工具限制")
        for key, value in (cfg.get("tool_limits") or {}).items():
            print("  {0:<22} {1}".format(key, value))
        section("联网搜索 / 界面")
        for key, value in (cfg.get("web_search") or {}).items():
            print("  {0:<22} {1}".format("web_search." + str(key), value))
        print("  {0:<22} {1}".format("ui.theme", (cfg.get("ui") or {}).get("theme")))
        print("  {0:<22} {1}".format("ui.browser", (cfg.get("ui") or {}).get("browser")))
        win = (cfg.get("ui") or {}).get("window") or {}
        print("  {0:<22} {1}x{2} · {3}".format(
            "ui.window", win.get("width"), win.get("height"), win.get("title")))
        section("上下文压缩")
        for key in ("enabled", "context_window", "trigger_ratio", "trigger_chars",
                    "keep_recent_tool_rounds", "max_output_chars", "dedupe", "min_gain_ratio"):
            print("  {0:<28} {1}".format("compression." + key,
                                         (cfg.get("compression") or {}).get(key)))
        section("每对话子进程")
        for key in ("idle_ttl", "max_restarts", "restart_backoff", "restart_cap"):
            print("  {0:<22} {1}".format("worker." + key,
                                         (cfg.get("worker") or {}).get(key)))
        section("实时桌面 · 槽位服务地址")
        gui = cfg.get("gui_runtime") or {}
        print("  {0:<22} {1}".format("gui_runtime.enabled", gui.get("enabled")))
        print("  {0:<22} {1}".format("gui_runtime.profile", gui.get("profile")))
        services = gui.get("services") or {}
        if isinstance(services, dict) and services:
            for slot, item in services.items():
                item = item if isinstance(item, dict) else {"base_url": item}
                addr = str(item.get("base_url") or "（未配置）")
                print("  {0:<22} {1}".format("services." + str(slot), addr))
        else:
            print("  （未配置任何槽位服务地址）")
        section("密钥栏")
        vault = cfg.get("vault") or []
        if vault:
            for item in vault:
                key = str(item.get("key") or "")[:20]
                state = "已启用" if item.get("enabled", True) is not False else "已停用"
                stored = "已设置（加密存放）" if item.get("has_value") else "未设置值"
                print(f"  |{key:<20}| {state} · {stored}")
        else:
            print("  （无，可在设置页「技能与提示词 → 密钥栏」添加）")
        section("其它")
        print("  提供商 {0} · 工具开关 {1} · 自定义 Prompt {2} · MCP {3}".format(
            len(cfg.get("providers") or []), len(cfg.get("tool_toggles") or {}),
            len(cfg.get("custom_prompts") or []), len(cfg.get("mcp_servers") or [])))
        self.note("修改配置请用 /set <键> <值>，/config 查看完整配置；密钥请在设置页管理。")

    @command("set", "/set [键 值]", "查看或修改配置项", "设置")
    def cmd_set(self, rest: list[str]) -> None:
        if not rest:
            section("可修改的配置项")
            for key, (kind, desc) in SETTABLE.items():
                value = config.get(key, "")
                if "api_key" in key and value:
                    value = "****"
                print("  " + cyan(key) + " " + dim("(" + kind + ")") + " = " + str(value) + "  " + dim(desc))
            self.note("示例: /set ai.temperature 0.3  ·  /set tool_limits.max_rounds 40")
            self.note("自定义配置: /set custom.my_key value")
            return
        key = rest[0]
        if key not in SETTABLE and not key.startswith("custom."):
            self.error("未知配置项: {0}（输入 /set 查看列表）".format(key))
            return
        if len(rest) < 2:
            self.error("请提供新值")
            return
        raw = " ".join(rest[1:])
        kind = "auto" if key.startswith("custom.") else SETTABLE[key][0]
        try:
            value = _convert(raw, kind)
        except Exception as exc:  # noqa: BLE001
            self.error("值格式不正确: {0}".format(exc))
            return
        config.set_value(key, value)
        shown = "****" if "api_key" in key and value else value
        self.ok("{0} = {1}".format(key, shown))

    @command("config", "/config [raw|reload]", "查看配置 / 热加载", "设置")
    def cmd_config(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "").lower()
        if sub == "reload":
            config.load(force=True)
            self.ok("配置已重新加载")
            return
        cfg = config.load() if sub == "raw" else config.public_config()
        print(json.dumps(cfg, ensure_ascii=False, indent=2))

    @command("passwd", "/passwd", "修改登录密码", "设置")
    def cmd_passwd(self, rest: list[str]) -> None:
        old = self.ask_password(paint("原密码: ", Ansi.YELLOW))
        if old != str(config.get("auth.password", "")):
            self.error("原密码不正确")
            return
        new = self.ask_password(paint("新密码（至少 4 位）: ", Ansi.YELLOW))
        if len(new) < 4:
            self.error("新密码至少 4 位")
            return

        def _mutate(cfg: dict) -> None:
            cfg["auth"]["password"] = new
            cfg["auth"]["setup_done"] = True

        config.update(_mutate)
        self.ok("密码已修改")

    @command("auth", "/auth [enable|disable]", "查看 / 切换 Web 登录认证", "设置")
    def cmd_auth(self, rest: list[str]) -> None:
        if rest:
            value = rest[0].lower() in ("1", "true", "on", "yes", "enable", "开")
            config.set_value("auth.enabled", value)
            self.ok("认证已" + ("开启" if value else "关闭"))
            return
        auth = config.get("auth", {}) or {}
        print("  认证     : " + ("开启" if auth.get("enabled", True) else "关闭"))
        print("  用户名   : " + str(auth.get("username")))
        print("  初始化   : " + ("已完成" if auth.get("setup_done") else "未完成"))
        print("  密码     : " + ("已设置" if auth.get("password") else "未设置"))
        self.note("修改用户名用 /set auth.username <名称>，修改密码用 /passwd。")

    @command("websearch", "/websearch [set 键 值]", "查看 / 修改联网搜索设置", "设置")
    def cmd_websearch(self, rest: list[str]) -> None:
        cfg = config.get("web_search", {}) or {}
        if rest and rest[0].lower() == "set" and len(rest) >= 3:
            key = rest[1]
            raw = " ".join(rest[2:])
            if key not in cfg:
                self.error("未知字段: " + key)
                return
            kind = "int" if isinstance(cfg[key], int) else "str"
            try:
                value = _convert(raw, kind)
            except Exception as exc:  # noqa: BLE001
                self.error(str(exc))
                return
            config.set_value("web_search." + key, value)
            self.ok("web_search.{0} = {1}".format(key, "****" if key == "api_key" and value else value))
            return
        for key, value in cfg.items():
            if key == "api_key" and value:
                value = "****"
            print("  {0:<14} {1}".format(key, value))
        self.note("修改: /websearch set max_results 5")

    @command("workspace", "/workspace [路径|chat 路径]", "查看 / 设置工作区（chat=仅本对话）", "设置")
    def cmd_workspace(self, rest: list[str]) -> None:
        if not rest:
            print("  当前工作区: " + str(config.workspace_dir()))
            if self.conv:
                print("  当前对话  : " + str(self.conv.get("workspace") or "（跟随默认）"))
            self.note("修改默认: /workspace <路径> · 仅本对话: /workspace chat <路径>")
            return
        if rest[0].lower() == "chat":
            if not self.conv:
                self.error("当前没有对话")
                return
            value = " ".join(rest[1:])
            target = config.resolve_workspace(value) if value else None
            if target is not None:
                if not target.is_dir():
                    self.error("目录不存在: {0}（工作区路径必须是已存在的目录，支持 ~ 或绝对路径）".format(target))
                    return
            conv = conversation_store.update(self.conv["id"], workspace=value)
            if conv is None:
                self.error("对话已不存在")
                return
            self.conv = conv
            self.ok("本对话工作区: " + (value or "（跟随默认）"))
            return
        self.cmd_set(["server.workspace", " ".join(rest)])

    @command("theme", "/theme dark|light", "设置界面主题", "设置")
    def cmd_theme(self, rest: list[str]) -> None:
        if not rest:
            self.note("当前主题: " + str(config.get("ui.theme", "dark")))
            return
        self.cmd_set(["ui.theme", rest[0]])

    @command("temperature", "/temperature <值>", "快捷设置采样温度", "设置")
    def cmd_temperature(self, rest: list[str]) -> None:
        self.cmd_set(["ai.temperature"] + rest)

    @command("maxtokens", "/maxtokens <值>", "快捷设置最大 token 数", "设置")
    def cmd_maxtokens(self, rest: list[str]) -> None:
        self.cmd_set(["ai.max_tokens"] + rest)

    @command("timeout", "/timeout <秒>", "快捷设置请求超时", "设置")
    def cmd_timeout(self, rest: list[str]) -> None:
        self.cmd_set(["ai.timeout"] + rest)

    # ---- 工具 / 技能 / MCP ------------------------------------------------ #

    @command("tools", "/tools list|doc|toggle|all|refresh|custom", "管理工具", "工具")
    def cmd_tools(self, rest: list[str]) -> None:
        from tools import loader as tool_loader

        sub = (rest[0] if rest else "list").lower()
        if sub == "refresh":
            tool_loader.refresh()
            self.ok("工具列表已刷新（{0} 个）".format(len(tool_loader.list_tools())))
            return
        if sub == "doc":
            if len(rest) < 2:
                self.error("用法: /tools doc <工具名>")
                return
            item = tool_loader.get_tool(rest[1])
            if not item:
                self.error("工具不存在: " + rest[1])
                return
            print(bold(cyan(rest[1])))
            print(str(item.get("doc") or ""))
            return
        if sub == "toggle":
            if len(rest) < 2:
                self.error("用法: /tools toggle <工具名> [on|off]")
                return
            name = rest[1]
            toggles = dict(config.get("tool_toggles", {}) or {})
            enabled = (rest[2].lower() not in ("off", "false", "0", "disable") if len(rest) > 2
                       else toggles.get(name, True) is False)
            toggles[name] = bool(enabled)
            config.set_value("tool_toggles", toggles)
            self.ok("工具 {0}: {1}".format(name, "启用" if enabled else "停用"))
            return
        if sub == "all":
            state = (rest[1] if len(rest) > 1 else "").lower()
            if state not in ("on", "off", "enable", "disable"):
                self.error("用法: /tools all on|off")
                return
            toggles = {t.get("name", ""): state in ("on", "enable") for t in tool_loader.list_tools()}
            config.set_value("tool_toggles", toggles)
            self.ok("已全部{0} {1} 个工具".format("启用" if state in ("on", "enable") else "停用", len(toggles)))
            return
        if sub == "custom":
            custom = dict(config.get("custom", {}) or {})
            action = (rest[1] if len(rest) > 1 else "").lower()
            if action == "set" and len(rest) >= 4:
                key = rest[2]
                raw = " ".join(rest[3:])
                if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
                    raw = raw[1:-1]
                try:
                    custom[key] = json.loads(raw)
                except json.JSONDecodeError:
                    custom[key] = raw
                config.set_value("custom", custom)
                self.ok("custom.{0} 已保存".format(key))
                return
            if action == "del" and len(rest) >= 3:
                custom.pop(rest[2], None)
                config.set_value("custom", custom)
                self.ok("custom.{0} 已删除".format(rest[2]))
                return
            if len(rest) > 1 and action not in ("list",):
                try:
                    value = json.loads(" ".join(rest[1:]))
                except json.JSONDecodeError as exc:
                    self.error("JSON 解析失败: {0}".format(exc))
                    return
                config.set_value("custom", value)
                self.ok("自定义配置已保存")
                return
            for key, value in custom.items():
                print("  {0} = {1}".format(cyan(str(key)), json.dumps(value, ensure_ascii=False)))
            self.note("修改: /tools custom set <键> <JSON或文本> · /tools custom del <键>")
            return
        if sub not in ("list", "ls"):
            self.error("用法: /tools list|doc|toggle|refresh|custom")
            return
        tools = tool_loader.list_tools()
        toggles = config.get("tool_toggles", {}) or {}
        limits = config.get("tool_limits", {}) or {}
        exposed = set(tool_loader.get_default_exposed_tool_names())
        rows = []
        for item in tools:
            name = item.get("name", "")
            enabled = item.get("enabled", toggles.get(name, True) is not False)
            state = green("✓") if enabled else red("✗")
            risk = yellow("高风险") if item.get("dangerous") else ""
            if not item.get("capability_ok", True):
                risk = red("缺依赖")
            rows.append([state, name, "*" if name in exposed else " ", risk,
                         _shorten(item.get("description", ""), 52, 1)])
        table(["启用", "工具名", "默认", "提示", "说明"], rows)
        self.note("共 {0} 个工具；限制: {1}".format(len(tools), "开启" if limits.get("enabled", True) else "关闭"))

    @command("mcp", "/mcp list|tools|refresh|add|delete|toggle", "管理 MCP 服务器", "工具")
    def cmd_mcp(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "list").lower()
        servers = config.get("mcp_servers", []) or []
        if sub == "add":
            name = self.ask(cyan("名称: "))
            command = self.ask(cyan("启动命令: "))
            if not name or not command:
                self.error("名称与命令必填")
                return
            args_raw = self.ask(cyan("参数（JSON 数组，可留空）: "), "[]")
            env_raw = self.ask(cyan("环境变量（JSON 对象，可留空）: "), "{}")
            cwd = self.ask(cyan("工作目录（可留空）: "))
            try:
                args = json.loads(args_raw) if args_raw else []
                env = json.loads(env_raw) if env_raw else {}
            except json.JSONDecodeError as exc:
                self.error("JSON 解析失败: {0}".format(exc))
                return

            def _mutate(cfg: dict) -> None:
                cfg.setdefault("mcp_servers", []).append({
                    "id": "mcp_" + os.urandom(4).hex(),
                    "name": name,
                    "command": command,
                    "args": args,
                    "env": env,
                    "cwd": cwd,
                    "enabled": True,
                })

            config.update(_mutate)
            self.ok("已添加 MCP 服务器: " + name)
            self.note("执行 /mcp refresh 连接并加载工具。")
            return
        if sub in ("delete", "toggle"):
            if len(rest) < 2:
                self.error("用法: /mcp {0} <名称或ID>".format(sub))
                return
            token = " ".join(rest[1:])
            matches = [s for s in servers if token in (str(s.get("id")), str(s.get("name")))
                       or str(s.get("name", "")).startswith(token)]
            if not matches:
                self.error("未找到 MCP 服务器")
                return
            target = matches[0]
            target_id = str(target.get("id") or target.get("name"))
            if sub == "delete":
                config.update(lambda cfg: cfg.__setitem__(
                    "mcp_servers", [s for s in cfg.get("mcp_servers", [])
                                    if str(s.get("id") or s.get("name")) != target_id]))
                self.ok("已删除: " + str(target.get("name")))
            else:
                def _mutate(cfg: dict) -> None:
                    for s in cfg.get("mcp_servers", []):
                        if s.get("name") == target.get("name"):
                            s["enabled"] = not s.get("enabled", True)

                config.update(_mutate)
                self.ok("已切换启用状态: " + str(target.get("name")))
            self.note("执行 /mcp refresh 使更改生效。")
            return

        async def _query() -> None:
            import mcp_manager

            if sub == "tools":
                tools = await mcp_manager.list_all_tools()
                if not tools:
                    self.note("暂无 MCP 工具")
                    return
                table(["工具名", "说明"], [[t.get("name", ""), _shorten(t.get("description", ""), 60, 1)]
                                          for t in tools])
                return
            if sub == "refresh":
                await mcp_manager.close_all()
                text = await mcp_manager.refresh_prompt()
                self.ok("MCP 已刷新，提示词 {0} 字符".format(len(text)))
                return
            if not servers:
                self.note("暂无 MCP 服务器，请用 /mcp add 添加")
                return
            try:
                statuses = await mcp_manager.status()
            except Exception as exc:  # noqa: BLE001
                self.error("获取状态失败: {0}".format(exc))
                return
            table(["名称", "命令", "启用", "连接", "工具数"], [[
                s.get("name", ""),
                " ".join([str(s.get("command") or "")] + [str(a) for a in (s.get("args") or [])]),
                green("是") if s.get("enabled") else red("否"),
                green("已连接") if s.get("connected") else yellow(str(s.get("error") or "未连接")),
                s.get("tools", 0),
            ] for s in statuses])

        self.run_async(_query())

    # ---- 自定义 Prompt / 系统提示词 -------------------------------------- #

    def _prompts(self) -> list[dict]:
        items = config.get("custom_prompts", []) or []
        return [p for p in items if isinstance(p, dict)]

    @command("prompts", "/prompts list|add|edit|delete|toggle", "管理自定义 Prompt", "提示词")
    def cmd_prompts(self, rest: list[str]) -> None:
        sub = (rest[0] if rest else "list").lower()
        items = self._prompts()
        if sub in ("add", "edit"):
            current: dict | None = None
            if sub == "edit":
                if not items:
                    self.error("暂无自定义 Prompt")
                    return
                token = " ".join(rest[1:])
                matches = [p for p in items if token in (str(p.get("id")), str(p.get("name")))]
                if not matches:
                    self.error("未找到 Prompt")
                    return
                current = matches[0]
            name = self.ask(cyan("名称: "), str(current.get("name") or "") if current else "")
            if not name:
                self.error("名称不能为空")
                return
            duplicate = any(p.get("id") != (current or {}).get("id") and str(p.get("name", "")).lower() == name.lower()
                            for p in items)
            if duplicate:
                self.error("已存在同名 Prompt")
                return
            content = self.ask_multiline("内容")
            if not content:
                self.error("内容不能为空")
                return
            if current:
                def _mutate(cfg: dict) -> None:
                    for p in cfg.get("custom_prompts", []):
                        if p.get("id") == current.get("id"):
                            p.update({"name": name, "content": content, "enabled": p.get("enabled", True)})

                config.update(_mutate)
                self.ok("已更新 Prompt: " + name)
            else:
                def _mutate(cfg: dict) -> None:
                    cfg.setdefault("custom_prompts", []).append({
                        "id": "prompt_" + os.urandom(6).hex(),
                        "name": name,
                        "content": content,
                        "enabled": True,
                    })

                config.update(_mutate)
                self.ok("已添加 Prompt: " + name)
            return
        if sub in ("delete", "toggle"):
            if len(rest) < 2:
                self.error("用法: /prompts {0} <名称或ID>".format(sub))
                return
            token = " ".join(rest[1:])
            ids = [str(p.get("id")) for p in items if token in (str(p.get("id")), str(p.get("name")))]
            if not ids:
                self.error("未找到 Prompt")
                return
            pid = ids[0]
            if sub == "delete":
                config.update(lambda cfg: cfg.__setitem__(
                    "custom_prompts", [p for p in cfg.get("custom_prompts", []) if p.get("id") != pid]))
                self.ok("已删除 Prompt")
            else:
                def _mutate(cfg: dict) -> None:
                    for p in cfg.get("custom_prompts", []):
                        if p.get("id") == pid:
                            p["enabled"] = not p.get("enabled", True)

                config.update(_mutate)
                self.ok("已切换启用状态")
            return
        if not items:
            self.note("暂无自定义 Prompt，请用 /prompts add 添加")
            return
        table(["启用", "ID", "名称", "内容预览"], [[
            green("✓") if p.get("enabled", True) else red("✗"),
            str(p.get("id", "")), str(p.get("name", "")), _shorten(p.get("content", ""), 60, 1),
        ] for p in items])

    @command("prompt", "/prompt", "查看当前系统提示词", "提示词")
    def cmd_prompt(self, rest: list[str]) -> None:
        async def _show() -> None:
            import mcp_manager
            import prompt_builder
            from tools import loader as tool_loader

            await mcp_manager.refresh_prompt()
            text = prompt_builder.build_system_prompt()
            print(dim("─" * 60))
            print(text)
            print(dim("─" * 60))
            enabled = sum(1 for p in (config.get("custom_prompts") or []) if p.get("enabled", True))
            self.note("{0} 字符 · {1} 个工具 · {2} 个启用的自定义 Prompt".format(
                len(text), len(tool_loader.registry()), enabled))

        self.run_async(_show())

    # ---- 文件 ------------------------------------------------------------- #

    @command("files", "/files [路径]", "列出工作区文件", "文件")
    def cmd_files(self, rest: list[str]) -> None:
        path = " ".join(rest) or "."
        target = resolve_path(path)
        if not target.exists():
            self.error("路径不存在: " + path)
            return
        if not target.is_dir():
            print("  " + str(relative(target)))
            return
        rows = []
        for entry in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
            rows.append([yellow(" dir ") if entry.is_dir() else "     ",
                         entry.name, relative(entry), entry.stat().st_size if entry.is_file() else ""])
        table(["", "名称", "路径", "大小"], rows)
        self.note("{0} 个条目 · 工作区 {1}".format(len(rows), config.workspace_dir()))

    @command("file", "/file <路径>", "读取工作区文本文件", "文件")
    def cmd_file(self, rest: list[str]) -> None:
        if not rest:
            self.error("用法: /file <路径>")
            return
        path = " ".join(rest)
        try:
            target = resolve_path(path, must_exist=True)
        except Exception as exc:  # noqa: BLE001
            self.error(str(exc))
            return
        if target.is_dir():
            self.error("这是目录，请用 /files")
            return
        try:
            content = read_text(target, limit=200000)
        except Exception as exc:  # noqa: BLE001
            self.error(str(exc))
            return
        print(dim("── " + str(relative(target)) + " " + "─" * 40))
        print(content)

    # ---- 更新 ------------------------------------------------------------- #

    @command("update", "/update check|status|apply", "检查 / 应用版本更新", "更新")
    def cmd_update(self, rest: list[str]) -> None:
        import git_update

        sub = (rest[0] if rest else "check").lower()
        if sub == "apply":
            result = git_update.start_update()
            if result.get("ok"):
                self.ok(result.get("message", "已启动更新"))
                self.note("更新完成后程序会自行重启；CLI 可安全退出。")
            else:
                self.error(result.get("message", "启动更新失败"))
            return
        if sub == "status":
            result = git_update.read_result()
            if not result:
                self.note("暂无更新结果记录")
                return
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        if sub not in ("check", "status", "apply"):
            self.error("用法: /update check|status|apply")
            return
        info = git_update.info()
        if info.get("error") and not info.get("is_repo"):
            self.error(info["error"])
            return
        print("  分支   : " + str(info.get("branch")))
        print("  本地   : " + str(info.get("local_head")) + "   远端: " + str(info.get("remote_head")))
        print("  状态   : " + ("有更新" if info.get("has_update") else "已是最新")
              + (" · 落后 {0} 个提交".format(info["behind"]) if info.get("behind") else ""))
        if info.get("dirty"):
            self.note("工作区有未提交改动")
        for commit in (info.get("commits") or [])[:10]:
            print("  " + yellow(str(commit.get("hash"))) + "  " + str(commit.get("subject")))
        if info.get("error"):
            self.note(yellow(info["error"]))
        if info.get("has_update"):
            self.note("执行 /update apply 应用更新。")


def ai_model_type(provider: dict, model: str) -> str:
    try:
        import ai_client

        return str(ai_client.model_type_of(provider, model))
    except Exception:  # noqa: BLE001
        return ""


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="main.py tui", description="Agents 本地终端界面（TUI）")
    parser.add_argument("--model", default="", help="本次会话使用的模型")
    parser.add_argument("--provider", default="", help="本次会话使用的提供商 ID")
    parser.add_argument("--mode", choices=("normal", "minimal"), default="", help="对话模式")
    parser.add_argument("--conversation", default="", help="启动时打开的对话 ID")
    parser.add_argument("--no-color", action="store_true", help="禁用彩色输出")
    args = parser.parse_args(argv)

    global USE_COLOR
    if args.no_color:
        USE_COLOR = False

    cli = CLI(args)
    try:
        cli.startup()
        cli.run()
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        cli.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(run_cli())
