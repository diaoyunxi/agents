"""System 提示词组装：内置规则 + 工具 tools.md + 技能文档 + MCP 说明 + 用户自定义 Prompt。"""

from __future__ import annotations

import config
from tools import loader as tool_loader
import skill_loader

CORE_RULES = """你是一个运行在本地工作区里的智能体 Agent，可以通过调用工具来读写文件、执行命令，真正帮用户完成工作。

# 工具调用协议（OpenAI function calling）

本项目的工具通过 OpenAI 标准的 function calling 提供：请求里会带上 `tools` 字段，
每个工具都是一个函数，附带参数 JSON Schema。请优先使用函数调用，而不是在正文里手写 JSON：

1. 需要执行某个操作时，直接调用对应的函数；参数必须严格符合该函数定义的 JSON Schema
   （键名、类型都要一致，不要臆造参数）。
2. 一次回复里可以多次调用函数，它们会被依次执行；还需要继续操作就继续调用。
3. 调用函数之前可以先输出一段说明性文字（例如「我先查看目录结构：」），会展示给用户。
4. 拿到函数结果后继续判断：是否还需要其它操作，或已可以给出最终答复。
5. 不需要调用工具时（例如只是回答问题），正常用正文回复即可，不要编造函数调用。
6. 参数非法或调用失败时工具会返回错误，请据错误修正后重试。
7. **结束协议（强制）**：任务真正完成时，调用函数 `stop`（可带 `reason` 说明）显式结束。
   - 只要还有可推进的工作就继续调用工具，不要提前调用 `stop`；
   - 任何一轮都不调用函数（含 `stop`）会被运行时判定为「未完成」并要求你继续推进；
   - `stop` 必须是你本轮的最后一次调用，调用后不要再输出其它函数调用。
8. 任务完成时用简洁的中文 Markdown 总结做了什么、改了哪些文件。

（兼容说明：极少数不支持 function calling 的模型，可在正文直接输出严格合法的
 JSON 对象 `{"tool":"工具名","arguments":{...}}` 来调用工具；但首选始终是上面的函数调用。）
"""

# 极简模式的全部系统提示词（15 字以内）：只保留身份与工作目标，协议由 tools 字段承载
MINIMAL_SYSTEM_PROMPT = "本地智能体，用工具完成任务。"

# 统一调度模式（lead）的全部系统提示词：只负责派发子任务，不直接干活
LEAD_SYSTEM_PROMPT = (
    "你是统一调度者（lead）：不直接执行任务，只通过 `task` 工具把子任务派发给子代理。\n"
    "收到请求后：拆解目标 → 用 task 派发（可指定模型、可选择等待完成或并行运行）→ 汇总结果。\n"
    "所有可用工具只有 `task`（以及结束信号 `stop`），其它工作一律交给子代理。"
)

# subagent 对话（sub）：在完整提示词基础上追加的约束说明
SUBAGENT_NOTE = (
    "# 子代理（subagent）运行约束\n"
    "- 本次对话是由主对话通过 `task` 工具创建的子代理，只承担被派发的子任务。\n"
    "- `task` 工具在本对话中已被禁用：不要再试图创建更下层的子代理。\n"
    "- 完成后直接给出结论（结论会被回传给主对话），并调用 `stop` 结束。"
)

def _limits_section() -> str:
    limits = config.get("tool_limits", {}) or {}
    lines = ["# 工具调用限制"]
    if not limits.get("enabled", True):
        lines.append("- 当前未启用调用限制，可自由调用工具，但仍需注意安全。")
        return "\n".join(lines)
    lines.append("- 单轮最多调用 {0} 次工具".format(limits.get("max_calls_per_round", 10)))
    lines.append("- 整个会话最多调用 {0} 次工具".format(limits.get("max_total_calls", 60)))
    lines.append("- 最多进行 {0} 轮工具交互".format(limits.get("max_rounds", 25)))
    allowed = limits.get("allowed_tools") or []
    denied = limits.get("denied_tools") or []
    if allowed:
        lines.append("- 仅允许调用：{0}".format(", ".join(allowed)))
    if denied:
        lines.append("- 禁止调用：{0}（调用会被拒绝并计入次数）".format(", ".join(denied)))
    confirm = limits.get("require_confirmation") or []
    if confirm:
        lines.append("- 以下工具需先征得用户确认：{0}".format(", ".join(confirm)))
    lines.append("- 工具 `stop` 为结束信号，不受以上允许/禁用列表与次数上限约束，始终可用。")
    return "\n".join(lines)


def _mcp_section() -> str:
    try:
        from mcp_manager import mcp_prompt_section
        return mcp_prompt_section()
    except Exception:  # noqa: BLE001
        return ""


def build_custom_prompt_section() -> str:
    """返回所有已启用的用户 Prompt；对手工修改产生的异常配置保持容错。"""

    configured = config.get("custom_prompts", []) or []
    if not isinstance(configured, list):
        return ""
    sections = []
    for item in configured:
        if not isinstance(item, dict) or item.get("enabled", True) is False:
            continue
        raw_content = item.get("content", "")
        if not isinstance(raw_content, str) or not raw_content.strip():
            continue
        name = str(item.get("name") or "未命名 Prompt").strip() or "未命名 Prompt"
        sections.append("## {0}\n\n{1}".format(name, raw_content.strip()))
    if not sections:
        return ""
    return "# 用户自定义 Prompt\n\n" + "\n\n".join(sections)


def build_system_prompt(extra: str = "", skill_names=None, minimal: bool = False,
                        mode: str = "") -> str:
    """组装完整 system 提示词。`skill_names` 为 None 时加载全部技能；为列表时只加载列出的技能。

    `mode` 为对话模式（与 chat/ 对话文件里的 mode 字段一致）：
      - `simple` 极简模式：只返回 15 字以内的 MINIMAL_SYSTEM_PROMPT，
        不注入工作区信息、工具文档、MCP、技能、调用限制、输出风格与自定义 Prompt。
      - `lead` 统一调度模式：只给调度规则（工具侧只暴露 task）。
      - `sub` subagent 对话：完整提示词 + 子代理运行约束（禁用 task）。
      - `main` 一般主对话（默认）：完整提示词。
    `minimal=True` 等价于 `mode="simple"`（向后兼容旧调用）。
    """

    mode = str(mode or "").strip().lower()
    if minimal and not mode:
        mode = "simple"
    if mode == "simple":
        return MINIMAL_SYSTEM_PROMPT
    if mode == "lead":
        return LEAD_SYSTEM_PROMPT

    from common import workspace_dir

    parts = [CORE_RULES]
    if mode == "sub":
        parts.append(SUBAGENT_NOTE)
    parts.append("# 工作区信息\n- 根目录：{0}\n- 当前时间：{1}".format(
        workspace_dir(), __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S")))

    tool_docs = tool_loader.build_prompt_section()
    parts.append("# 可用工具\n\n" + tool_docs if tool_docs else "# 可用工具\n\n（当前没有内置工具）")

    mcp = _mcp_section()
    if mcp:
        parts.append(mcp)

    skills = skill_loader.build_prompt_section(skill_names)
    if skills:
        parts.append(skills)

    parts.append(_limits_section())
    parts.append("# 输出风格\n- 默认使用中文，结构清晰，善用 Markdown 小标题、列表与代码块。\n- 引用代码时标明文件路径与关键行。\n- 不要输出与任务无关的客套话。")
    custom_prompts = build_custom_prompt_section()
    if custom_prompts:
        parts.append(custom_prompts)
    # 密钥栏：只注入键名占位符与用法，绝不注入真实值
    from secret_vault import build_prompt_section as _vault_section
    vault_note = _vault_section()
    if vault_note:
        parts.append(vault_note)
    if extra.strip():
        parts.append(extra.strip())
    return "\n\n".join(p for p in parts if p)


def build_user_context() -> str:
    from common import workspace_dir
    root = workspace_dir()
    try:
        entries = sorted(p.name + ("/" if p.is_dir() else "") for p in root.iterdir())
    except OSError:
        entries = []
    listing = "\n".join(entries[:80]) or "(空)"
    return "当前工作区根目录内容：\n" + listing


def refresh() -> str:
    tool_loader.refresh()
    return build_system_prompt()
