#!/usr/bin/env python3
"""TUI 输入层：基于 prompt_toolkit 的交互式行编辑器。

替代早期 CLI 中自己读 termios / 手工重绘屏幕的输入实现。命令补全、历史、
多行编辑、中文输入、光标移动和清屏都交给 prompt_toolkit 处理，避免转义序列、
宽字符和终端状态残留导致的各种 bug。

对外只暴露 :class:`TUIInput`，接口与主程序输入保持一致：
    read()          单行输入（``/`` 命令会弹出补全菜单；输入 ``\"\"\"`` 进入多行）
    read_multiline() 多行输入（``\"\"\"`` 或单独一行 ``.`` 结束）
    ask()           单行提问
    ask_password()  密码输入（不回显）

非 TTY（管道 / 重定向）时自动退回普通 ``input()``，保持脚本化用法可用。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from typing import Any, Callable

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import ANSI
from prompt_toolkit.history import InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.shortcuts import CompleteStyle
from prompt_toolkit.styles import Style

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")

Suggestion = dict[str, str]
SuggestProvider = Callable[[str], list[Suggestion]]


def plain(text: Any) -> str:
    """去掉 ANSI 颜色码，供非 TTY 输入或纯文本提示使用。"""

    return _ANSI_RE.sub("", str(text))


def _shorten(text: str, limit: int = 90) -> str:
    value = " ".join(str(text or "").split())
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


class CommandCompleter(Completer):
    """把 CLI 的命令提示转换为 prompt_toolkit 补全项。

    ``provider`` 接收当前输入行，返回 ``insert / start / usage / desc / detail``
    组成的提示项。补全菜单由 prompt_toolkit 自己渲染，不需要手工擦写终端。
    """

    def __init__(self, provider: SuggestProvider) -> None:
        self.provider = provider

    def get_completions(self, document: Document, complete_event: Any) -> Iterable[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/"):
            return
        for item in self.provider(text):
            insert = str(item.get("insert", ""))
            start = int(item.get("start", len(text)) or len(text))
            # prompt_toolkit 的 start_position 相对光标：0 表示只插入到光标处，
            # 负数表示先删掉光标前的 N 个字符（用于替换正在输入的命令片段）。
            relative = max(-len(text), min(0, start - len(text)))
            usage = str(item.get("usage") or insert or "").strip()
            desc = str(item.get("desc") or "").strip()
            detail = str(item.get("detail") or "").strip()
            meta = desc if not detail or detail == desc else desc + " · " + detail
            yield Completion(
                insert,
                start_position=relative,
                display=usage or None,
                display_meta=_shorten(meta) or None,
            )


class TUIInput:
    """prompt_toolkit 输入器：补全 / 历史 / 多行 / 密码输入。"""

    def __init__(
        self,
        history: list[str] | None = None,
        suggest: SuggestProvider | None = None,
        color: bool = True,
    ) -> None:
        self.history = history if history is not None else []
        self.suggest = suggest
        self.color = color
        self._history = InMemoryHistory()
        for item in reversed(self.history):
            self._history.append_string(str(item))
        self._sessions: dict[str, PromptSession] = {}
        self._style = Style.from_dict({
            "toolbar": "fg:#888888",
            "toolbar.key": "fg:#5fafff bold",
            "completion-menu.completion.current": "bg:#224466 fg:#ffffff",
            "completion-menu.meta.completion.current": "bg:#224466 fg:#dddddd",
        })

    @property
    def interactive(self) -> bool:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())

    # ---- 会话 ------------------------------------------------------------- #

    def _session(self, name: str, **kwargs: Any) -> PromptSession:
        cached = self._sessions.get(name)
        if cached is not None:
            return cached
        options: dict[str, Any] = {
            "complete_style": CompleteStyle.MULTI_COLUMN,
            "reserve_space_for_menu": 8,
            "style": self._style,
            "wrap_lines": True,
        }
        if not self.color:
            options["color_depth"] = ColorDepth.DEPTH_1_BIT
        options.update(kwargs)
        session = PromptSession(**options)
        self._sessions[name] = session
        return session

    @staticmethod
    def _clear_on_escape() -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("escape")
        def _clear(event: Any) -> None:
            event.current_buffer.reset()

        return bindings

    def _toolbar(self, multiline: bool = False, suggest: bool = True) -> list[tuple[str, str]]:
        items = [
            ("↑↓", "历史"),
            ("Enter", "发送"),
            ("Esc", "清空"),
            ("Ctrl+C", "中断"),
            ("Ctrl+D", "退出"),
        ]
        if suggest:
            items[1:1] = [("Tab", "补全"), ("↑↓", "选择")]
        if multiline:
            items = [("\"\"\" / .", "结束多行"), ("Ctrl+C", "中断")]
        parts: list[tuple[str, str]] = []
        for index, (key, label) in enumerate(items):
            if index:
                parts.append(("class:toolbar", "  ·  "))
            parts.append(("class:toolbar.key", key))
            parts.append(("class:toolbar", " " + label))
        return parts

    def _message(self, prompt: Any) -> Any:
        return ANSI(prompt) if self.color else plain(prompt)

    def _remember(self, value: str) -> None:
        if not value.strip():
            return
        self.history.append(value)
        if len(self.history) > 200:
            del self.history[:-200]
        self._history.append_string(value)

    # ---- 公开接口 --------------------------------------------------------- #

    def read(self, prompt: Any, *, hints: bool = True, multiline: bool = True) -> str:
        """读取一行输入；``hints`` 开启时 ``/`` 会显示命令补全。"""

        if not self.interactive:
            value = input(plain(prompt))
        else:
            session = self._session(
                "main" if hints else "plain-read",
                completer=CommandCompleter(self.suggest) if hints and self.suggest else None,
                history=self._history if hints else InMemoryHistory(),
                bottom_toolbar=self._toolbar(suggest=bool(self.suggest)) if hints else None,
                key_bindings=self._clear_on_escape(),
                enable_history_search=hints,
            )
            value = session.prompt(message=self._message(prompt))
        if multiline and value.strip() == '"""':
            return self.read_multiline()
        self._remember(value)
        return value

    def ask(self, prompt: Any, default: str = "") -> str:
        """单行提问；空输入返回默认值。"""

        if self.interactive:
            value = self._session("plain-ask").prompt(message=self._message(prompt)).strip()
        else:
            value = input(plain(prompt)).strip()
        return value or default

    def ask_password(self, prompt: Any) -> str:
        """密码输入，输入内容不回显。"""

        if self.interactive:
            return self._session("password", is_password=True).prompt(message=self._message(prompt))
        try:
            import getpass
        except ImportError:  # pragma: no cover - Python 标准库始终可用
            return input(plain(prompt))
        return getpass.getpass(plain(prompt))

    def read_multiline(self, prompt: Any = "│ ") -> str:
        """多行输入：单独一行 ``\"\"\"`` 或 ``.`` 结束。"""

        if not self.interactive:
            lines: list[str] = []
            while True:
                try:
                    line = input(plain(prompt))
                except EOFError:
                    break
                if line.strip() in ('"""', "."):
                    break
                lines.append(line)
            return "\n".join(lines).strip()

        bindings = KeyBindings()

        # eager：优先于 prompt_toolkit 多行模式默认的「Enter 插入换行」绑定
        @bindings.add("enter", eager=True)
        def _enter(event: Any) -> None:
            document = event.current_buffer.document
            lines = document.text.splitlines()
            current = lines[-1].strip() if lines else ""
            # 起始的 \"\"\" 已在单行输入时被消费，因此单独一行 \"\"\" 就是结束标记；
            # 直接调用 read_multiline() 时也可能保留起始分隔符，同样兼容。
            done = (
                current == "."
                or current == '"""'
                or (current.startswith('"""') and current.endswith('"""') and len(current) >= 6)
            )
            if done:
                event.current_buffer.validate_and_handle()
            else:
                event.current_buffer.insert_text("\n")

        @bindings.add("escape")
        def _clear(event: Any) -> None:
            event.current_buffer.reset()

        session = self._session(
            "multiline",
            multiline=True,
            prompt_continuation="   ",
            bottom_toolbar=self._toolbar(multiline=True),
            key_bindings=bindings,
        )
        return self._clean_multiline(session.prompt(message=self._message(prompt)))

    @staticmethod
    def _clean_multiline(raw: str) -> str:
        """去掉首尾的 ``\"\"\"`` 分隔符与结束标记行。"""

        text = str(raw or "").replace("\r\n", "\n")
        stripped = text.strip()
        if stripped.startswith('"""'):
            start = text.find('"""') + 3
            end = text.rfind('"""')
            if end >= start:
                text = text[start:end]
            else:
                text = text[start:]
        else:
            lines = text.splitlines()
            if lines and lines[-1].strip() in ('"""', "."):
                lines = lines[:-1]
            text = "\n".join(lines)
        return text.strip("\n").strip()
