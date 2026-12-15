#!/usr/bin/env python3
"""纯代码上下文压缩：达到设定长度或占比时裁剪发给模型的 messages。

不调用模型做摘要、不引入 tokenizer。触发后按顺序做三件事：

1. **丢掉已消费完的 tool result**：历史轮次的 ``role=tool`` 消息只保留
   ``role`` / ``tool_call_id``（必须保留，否则 OpenAI function calling 配对
   会被 API 拒绝），content 换成占位；正文调用路径的「[工具执行结果]」块同理。
   最近 ``keep_recent_tool_rounds`` 轮保留全文。
2. **去重**：完全重复的消息折叠、重复工具输出折叠；带 ``tool_calls`` 的
   assistant 与最后一条用户输入永不删除，避免破坏配对与当前输入。
3. **剥固定模板**：运行时反复注入的模板文本（idle 续推提醒、解析错误指南、
   工具结果包装行、工作区目录清单、多模态 base64 图片块）整段剥离或截断。

长度按 ``字符数 // 4`` 近似 token（中英文混合的粗略估算，不是精确计数），
因此阈值是「估算触发」而非严格窗口计数；真正的硬上限仍由模型接口决定。
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import config

# 固定模板标记：用「首行前缀 / 包含」识别，避免模板内变量导致精确匹配失效。
IDLE_PUSH_MARKER = "（运行时提醒）"
RESULT_BLOCK_MARKER = "[工具执行结果]"
PARSE_GUIDE_MARKER = "请重新输出一个严格合法的 JSON 对象"
NEXT_STEP_MARKER = "请根据以上结果决定下一步"
STOPPED_MARKER = "你已调用 `stop`"
PARSE_NOTICE_MARKER = "注意：上述工具调用因为"
USER_CONTEXT_MARKER = "当前工作区根目录内容："

TOOL_PLACEHOLDER = "（工具结果已被模型消费，内容已压缩）"
BLOCK_PLACEHOLDER = "（上一轮工具执行结果已被消费，内容已压缩）"
DUP_PLACEHOLDER = "（重复输出，已折叠）"
CONTEXT_PLACEHOLDER = "（工作区目录清单已压缩，需要时请调用 list_dir 重新查看）"
IMAGE_PLACEHOLDER = "（工具返回的图片已压缩，需要时请重新读取）"
TRUNCATED_SUFFIX = "…（已截断）"

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "context_window": 128000,     # 设定的上下文长度（估算 token）
    "trigger_ratio": 0.80,        # 占比阈值：估算 token / context_window
    "trigger_chars": 0,           # 绝对字符阈值，0 = 不启用
    "keep_recent_tool_rounds": 2,
    "max_output_chars": 2000,
    "dedupe": True,
    "min_gain_ratio": 0.05,       # 收益低于此比例则不改写 messages
}


def _cfg() -> dict[str, Any]:
    """读配置并做类型/范围收敛；非法值回落默认。"""
    out = dict(DEFAULTS)
    for key, default in DEFAULTS.items():
        raw = config.get("compression." + key, default)
        if isinstance(default, bool):
            out[key] = (raw.strip().lower() in ("1", "true", "yes", "on")
                        if isinstance(raw, str) else bool(raw))
        elif isinstance(default, int):
            try:
                out[key] = max(0, int(raw))
            except (TypeError, ValueError):
                pass
        elif isinstance(default, float):
            try:
                out[key] = max(0.0, min(1.0, float(raw)))
            except (TypeError, ValueError):
                pass
    return out


# --------------------------------------------------------------------------- #
# 长度估算与触发判断
# --------------------------------------------------------------------------- #


def _content_text(message: dict) -> str:
    """把 content（str / 多模态 list / None）转成可比较、可计长的文本。"""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                parts.append(str(part))
                continue
            if part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            elif part.get("type") == "image_url":
                # base64 图片是请求体里最大的部分，按真实长度计长，否则会低估到不触发压缩
                parts.append(str((part.get("image_url") or {}).get("url") or ""))
            else:
                parts.append(json.dumps(part, ensure_ascii=False, default=str))
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _message_chars(message: dict) -> int:
    """单条消息估算字符数：content + function calling 参数 + 少量结构开销。"""
    total = len(_content_text(message)) + 8
    for call in message.get("tool_calls") or []:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        total += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or "")) + 16
    return total


def estimate_chars(messages: list[dict]) -> int:
    return sum(_message_chars(m) for m in messages if isinstance(m, dict))


def estimate_tokens(messages: list[dict]) -> int:
    return estimate_chars(messages) // 4


def should_compress(messages: list[dict], cfg: dict | None = None) -> tuple[bool, dict]:
    """两个阈值任一命中即触发：估算 token 占 context_window 的比例 / 绝对字符数。"""
    c = {**DEFAULTS, **(cfg or _cfg())}
    chars = estimate_chars(messages)
    tokens = chars // 4
    info = {
        "enabled": bool(c["enabled"]), "chars": chars, "tokens": tokens,
        "context_window": int(c["context_window"]), "trigger_ratio": float(c["trigger_ratio"]),
        "trigger_chars": int(c["trigger_chars"]), "triggered_by": "",
    }
    if not c["enabled"]:
        return False, info
    ratio_hit = (c["trigger_ratio"] > 0 and c["context_window"] > 0
                 and tokens >= c["context_window"] * c["trigger_ratio"])
    chars_hit = c["trigger_chars"] > 0 and chars >= c["trigger_chars"]
    if ratio_hit:
        info["triggered_by"] = "ratio"
    if chars_hit:
        info["triggered_by"] = "chars" if not info["triggered_by"] else "ratio+chars"
    return bool(ratio_hit or chars_hit), info


# --------------------------------------------------------------------------- #
# 三种压缩手段
# --------------------------------------------------------------------------- #


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:24]


def _has_assistant_after(messages: list[dict], index: int) -> bool:
    """工具结果后面已有 assistant 回复 ⇒ 该结果已被模型消费完。"""
    return any(m.get("role") == "assistant" for m in messages[index + 1:]
               if isinstance(m, dict))


def _protected_indices(messages: list[dict], keep_rounds: int) -> set[int]:
    """最近 N 个工具结果块（assistant.tool_calls / 正文结果块）及其 tool 消息。"""
    if keep_rounds <= 0:
        return set()
    starts: list[int] = []
    for i, m in enumerate(messages):
        if not isinstance(m, dict):
            continue
        if m.get("role") == "assistant" and m.get("tool_calls"):
            starts.append(i)
        elif (m.get("role") == "user" and isinstance(m.get("content"), str)
              and m["content"].lstrip().startswith(RESULT_BLOCK_MARKER)):
            starts.append(i)
    protected: set[int] = set()
    for i in starts[-keep_rounds:]:
        protected.add(i)
        j = i + 1
        while j < len(messages) and messages[j].get("role") == "tool":
            protected.add(j)
            j += 1
    return protected


def _trim_tool_content(content: Any, max_chars: int) -> Any:
    """保留最近轮工具结果：剥多模态 base64 图片、截断超长输出。"""
    if isinstance(content, list):
        parts: list[dict] = []
        has_image = False
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                text = str(part.get("text") or "")
                parts.append({"type": "text",
                              "text": text[:max_chars] + (TRUNCATED_SUFFIX if len(text) > max_chars else "")})
            elif part.get("type") == "image_url":
                has_image = True
            else:
                parts.append(part)
        if has_image:
            parts.append({"type": "text", "text": IMAGE_PLACEHOLDER})
        return parts or [{"type": "text", "text": ""}]
    text = str(content or "")
    if len(text) > max_chars:
        return text[:max_chars] + TRUNCATED_SUFFIX
    return text


def _strip_result_template(content: str, max_chars: int) -> str:
    """剥掉「[工具执行结果]」块里的固定包装行，只留工具名/状态/输出。"""
    kept: list[str] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if (stripped.startswith(RESULT_BLOCK_MARKER)
                or stripped.startswith("  参数: ")
                or stripped.startswith("  图片: ")
                or stripped.startswith(NEXT_STEP_MARKER)
                or stripped.startswith(STOPPED_MARKER)
                or stripped.startswith(PARSE_NOTICE_MARKER)
                or stripped.startswith(PARSE_GUIDE_MARKER)
                or stripped.startswith("  1) ") or stripped.startswith("  2) ")
                or stripped.startswith("  3) ") or stripped.startswith("  4) ")
                or stripped.startswith("  5) ")):
            continue
        if stripped.startswith("  输出: "):
            out = stripped[len("  输出: "):]
            if len(out) > max_chars:
                out = out[:max_chars] + TRUNCATED_SUFFIX
            kept.append("  输出: " + out)
            continue
        kept.append(line)
    return "\n".join(kept) if kept else BLOCK_PLACEHOLDER


def _strip_user_context(system: str) -> str:
    """剥掉 system 末尾固定注入的工作区目录清单。

    run_chat 里该清单是 ``system + "\\n\\n" + build_user_context()`` 的最后一段，
    因此 rpartition 的 tail 就是清单本身；若 marker 出现在别处且后面还有
    Markdown 章节（标题行），说明不是这段模板，保持原样。
    """
    head, sep, tail = system.rpartition(USER_CONTEXT_MARKER)
    if not sep:
        return system
    if any(line.lstrip().startswith("# ") for line in tail.splitlines()):
        return system
    return head.rstrip() + "\n" + CONTEXT_PLACEHOLDER


def compress(messages: list[dict], cfg: dict | None = None) -> tuple[list[dict], dict]:
    """返回 (压缩后的 messages, 统计)。收益不足时原样返回，不做无意义改写。"""
    c = {**DEFAULTS, **(cfg or _cfg())}
    out = copy.deepcopy(messages)
    keep_rounds = int(c["keep_recent_tool_rounds"])
    max_chars = max(64, int(c["max_output_chars"]))
    protected = _protected_indices(out, keep_rounds)
    last_user = max((i for i, m in enumerate(out)
                     if isinstance(m, dict) and m.get("role") == "user"), default=-1)
    stats: dict[str, Any] = {
        "applied": False, "tool_results_dropped": 0, "templates_removed": 0,
        "duplicates_folded": 0, "outputs_truncated": 0, "chars_before": estimate_chars(out),
    }

    seen_messages: set[str] = set()
    seen_outputs: set[str] = set()
    result: list[dict] = []
    for i, original in enumerate(out):
        if not isinstance(original, dict):
            result.append(original)
            continue
        m = dict(original)
        role = m.get("role")
        content = m.get("content")

        # (3a) 固定模板：idle 续推提醒整条删除（当前用户输入永不删）
        if (role == "user" and isinstance(content, str)
                and content.lstrip().startswith(IDLE_PUSH_MARKER) and i != last_user):
            stats["templates_removed"] += 1
            continue

        # (3b) 固定模板：system 末尾的工作区目录清单
        if role == "system" and isinstance(content, str) and USER_CONTEXT_MARKER in content:
            stripped = _strip_user_context(content)
            if stripped != content:
                m["content"] = stripped
                stats["templates_removed"] += 1

        is_tool = role == "tool"
        is_result_block = (role == "user" and isinstance(m.get("content"), str)
                           and m["content"].lstrip().startswith(RESULT_BLOCK_MARKER))
        consumed = _has_assistant_after(out, i)

        # (1) 丢掉已消费完的 tool result（保留配对所需的 role / tool_call_id）
        if (is_tool or is_result_block) and consumed and i not in protected:
            m["content"] = TOOL_PLACEHOLDER if is_tool else BLOCK_PLACEHOLDER
            stats["tool_results_dropped"] += 1
        elif is_tool and i in protected:
            # (3c) 最近轮：剥 base64 图片、截断超长输出
            trimmed = _trim_tool_content(m.get("content"), max_chars)
            if trimmed != m.get("content"):
                m["content"] = trimmed
                stats["outputs_truncated"] += 1
        elif is_result_block and i in protected:
            # (3d) 最近轮：剥掉工具结果的固定包装行
            stripped = _strip_result_template(str(m.get("content") or ""), max_chars)
            if stripped != m.get("content"):
                m["content"] = stripped
                stats["templates_removed"] += 1

        text = _content_text(m)
        # (2) 去重
        if c["dedupe"]:
            sig = _hash(str(role) + "\x00" + text)
            if is_tool:
                # tool 消息不能删：删了会破坏 tool_call_id 配对，只折叠 content
                out_sig = _hash(text)
                if sig in seen_messages or (out_sig in seen_outputs and text != TOOL_PLACEHOLDER):
                    m["content"] = DUP_PLACEHOLDER
                    stats["duplicates_folded"] += 1
                else:
                    seen_messages.add(sig)
                    seen_outputs.add(out_sig)
            elif i == last_user or (role == "assistant" and m.get("tool_calls")):
                # 当前用户输入 / 带 tool_calls 的 assistant 永不删除
                pass
            elif sig in seen_messages:
                stats["duplicates_folded"] += 1
                continue
            else:
                seen_messages.add(sig)
        result.append(m)

    stats["chars_after"] = estimate_chars(result)
    gain = (stats["chars_before"] - stats["chars_after"]) / max(1, stats["chars_before"])
    stats["gain_ratio"] = round(gain, 4)
    if gain < c["min_gain_ratio"]:
        stats["reason"] = "gain_too_small"
        return list(messages), stats
    stats["applied"] = True
    stats["tokens_before"] = stats["chars_before"] // 4
    stats["tokens_after"] = stats["chars_after"] // 4
    return result, stats


def maybe_compress(messages: list[dict], cfg: dict | None = None) -> dict:
    """达到阈值就**原地**替换 messages（保持闭包引用的对象不变）。

    返回统计字典；未触发或收益不足时 ``applied=False`` 且 messages 不变。
    """
    c = {**DEFAULTS, **(cfg or _cfg())}
    hit, info = should_compress(messages, c)
    if not hit:
        return {"applied": False, **info}
    compressed, stats = compress(messages, c)
    if stats.get("applied"):
        messages[:] = compressed
    return {**info, **stats}


def describe(stats: dict) -> str:
    """给事件/日志用的一行说明。"""
    get = stats.get
    return (f"上下文已自动压缩（触发: {get('triggered_by', '')}）："
            f"{get('chars_before', 0)} → {get('chars_after', 0)} 字符，"
            f"约 {get('tokens_before', 0)} → {get('tokens_after', 0)} token；"
            f"丢弃已消费工具结果 {get('tool_results_dropped', 0)} 条、"
            f"去重 {get('duplicates_folded', 0)} 条、剥模板 {get('templates_removed', 0)} 处")


__all__ = [
    "DEFAULTS", "compress", "describe", "estimate_chars", "estimate_tokens",
    "maybe_compress", "should_compress",
]
