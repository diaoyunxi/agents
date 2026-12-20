#!/usr/bin/env python3
"""密钥栏：模型用 ``|KEY|`` 占位，工具执行前才把整个参数值换成真实密钥。

真实值只出现在「传给工具的 resolved 参数」里，绝不进入模型上下文、事件流、
会话文件、续跑快照或配置公开视图。配置里的值用 config.encrypt_secret 加密存放。

替换规则（用户确认：整值精确匹配 + 反斜杠转义）：
- 参数值恰好是 ``|KEY|`` → 换成真实值；
- 参数值恰好是 ``\\|KEY\\|`` → 视为字面量 ``|KEY|``，且不再做第二轮替换；
- 其它文本（含 ``Bearer |KEY|`` 这样的内嵌子串）一律原样，不做子串替换。

每次工具派发前重新读配置，所以设置页改密钥后下一次工具调用即生效。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

import config

PLACEHOLDER_RE = re.compile(r"^\|([A-Za-z0-9_][A-Za-z0-9_.-]*)\|$")
ESCAPED_RE = re.compile(r"^\\\|([A-Za-z0-9_][A-Za-z0-9_.-]*)\\\|$")
MASK_MIN_LEN = 4  # 过短的密钥不做输出脱敏，避免把普通文本里的短串误换成占位符


def _items() -> list[dict]:
    raw = config.get("vault", []) or []
    return [item for item in raw if isinstance(item, dict)]


def enabled_keys() -> list[str]:
    """返回已启用且已有密文的键名（不含任何值），供提示词与错误提示使用。"""
    return [str(item.get("key") or "") for item in _items()
            if item.get("enabled", True) is not False
            and item.get("ciphertext") and str(item.get("key") or "").strip()]


def secrets() -> dict[str, str]:
    """键名 → 真实值；每次调用重新读配置，支持热更新。"""
    out: dict[str, str] = {}
    for item in _items():
        if item.get("enabled", True) is False:
            continue
        key = str(item.get("key") or "").strip()
        value = config.decrypt_secret(item)
        if key and value:
            out[key] = value
    return out


@dataclass
class ResolveResult:
    resolved: Any = None      # 传给工具的真实参数
    display: Any = None       # 给事件流/会话文件/模型的占位符版
    missing: list[str] = field(default_factory=list)  # 引用了未配置/停用/无法解密的键
    replaced: list[str] = field(default_factory=list)  # 实际替换的键（不暴露值）


def _walk(value: Any, table: dict[str, str],
          result: ResolveResult) -> tuple[Any, Any]:
    """深度遍历 dict / list / str，返回 (resolved, display)。"""
    if isinstance(value, dict):
        r, d = {}, {}
        for k, v in value.items():
            r[k], d[k] = _walk(v, table, result)
        return r, d
    if isinstance(value, list):
        pairs = [_walk(v, table, result) for v in value]
        return [p[0] for p in pairs], [p[1] for p in pairs]
    if not isinstance(value, str):
        return value, value

    escaped = ESCAPED_RE.match(value)
    if escaped:
        # 字面量写法：还原成 |KEY| 文本，且不再参与替换（避免递归）
        literal = "|" + escaped.group(1) + "|"
        return literal, value

    matched = PLACEHOLDER_RE.match(value)
    if matched:
        key = matched.group(1)
        if key in table:
            if key not in result.replaced:
                result.replaced.append(key)
            return table[key], value
        result.missing.append(key)
        return value, value
    # 整值精确匹配：其它字符串（含内嵌占位符）原样返回
    return value, value


def resolve_arguments(arguments: Any) -> ResolveResult:
    """解析一份工具调用参数，产出 resolved / display / missing / replaced。"""
    result = ResolveResult()
    table = secrets()
    result.resolved, result.display = _walk(arguments, table, result)
    result.missing = sorted(set(result.missing))
    return result


def missing_message(missing: list[str]) -> str:
    """未配置键的拒绝消息：只列键名，绝不暴露任何值。"""
    keys = enabled_keys()
    available = "、".join("|" + k + "|" for k in keys) or "（当前没有已启用的密钥）"
    return ("工具参数引用了未配置、已停用或无法解密的密钥占位符："
            + "、".join("|" + k + "|" for k in missing)
            + "。可用占位符：" + available
            + "。请在「设置 → 技能与提示词 → 密钥栏」配置后重试；"
              "若参数值本就是字面量 |KEY|，请写成 \\|KEY\\|。")


def mask_text(text: Any) -> str:
    """把真实值在文本中换回占位符，用于工具输出/错误回显脱敏。"""
    out = str(text or "")
    for key, value in sorted(secrets().items(), key=lambda kv: -len(kv[1])):
        if len(value) >= MASK_MIN_LEN and value in out:
            out = out.replace(value, "|" + key + "|")
    return out


def build_prompt_section() -> str:
    """System 提示词里的用法说明：只列键名，绝不含值。"""
    keys = enabled_keys()
    if not keys:
        return ""
    listing = "、".join("|" + k + "|" for k in keys)
    return (
        "# 密钥占位符\n"
        "部分工具参数需要密钥，但你不应、也无法知道真实值。需要填写时，把该参数的"
        "整个值写成下面的占位符，运行时会在执行工具前替换：\n"
        f"- 可用占位符：{listing}\n"
        "- 只做整值精确匹配：参数值必须恰好等于占位符，不要把它嵌在其它文本里，"
        "也不要加引号、空格或 Bearer 之类的前缀。\n"
        "- 若参数值本身就要是字面量 |KEY|，写成 \\|KEY\\|，运行时会去掉转义且不再替换。\n"
        "- 不要猜测、编造或在回复里输出真实密钥；工具结果里的密钥会被自动换回占位符。"
    )


__all__ = [
    "ResolveResult", "build_prompt_section", "enabled_keys", "mask_text",
    "missing_message", "resolve_arguments", "secrets",
]
