#!/usr/bin/env python3
"""对话运行时：模型输出 -> 解析工具调用 -> 执行工具 -> 回灌结果。

以异步生成器产出事件，供后端 SSE 推送给前端：
thinking / delta（思考与正文增量）、message（本轮结构化片段）、
tool_start / tool_end（工具调用）、changes（文件变更）、limit / error / end。
"""

from __future__ import annotations

import json
import time
import uuid

import ai_client
import config
import context_compressor
import function_tools
import interaction
import mcp_manager
import prompt_builder
import secret_vault
import skill_loader
import tool_parser
from common import ChangeCollector
from tools import loader as tool_loader

# 控制信号工具：模型调用它即表示「本次任务到此结束」
STOP_TOOL = "stop"

# 极简模式下唯一暴露的业务工具：通过终端完成读写文件、执行命令等工作
MINIMAL_MODE_TOOL = "execute_command"

# 极简模式下两个工具的介绍，各自不超过 15 字
MINIMAL_TOOL_DESCRIPTIONS = {
    MINIMAL_MODE_TOOL: "在工作区执行命令",
    STOP_TOOL: "任务完成后调用以结束",
}

# 模型未调用任何工具时的续推提示；连续触发到上限则强制结束，避免死循环
IDLE_PUSH_LIMIT = 3
IDLE_PUSH_TEMPLATE = (
    "（运行时提醒）你这一轮没有调用任何工具，任务尚未被标记为结束。\n"
    "请继续推进：如果还有工作没做，就调用相应工具去做；如果确实已经完成，"
    "请调用工具 `{stop}` 来显式结束（可带参数 reason 说明理由）。"
).format(stop=STOP_TOOL)
IDLE_GIVE_UP = "已连续 {0} 轮未调用任何工具，本次任务到此结束。"

def resolve_provider(provider_id: str = "", model: str = "") -> tuple:
    """返回 (provider, model)；请求未指定时回落到 config 中的当前选择。"""
    providers = config.get("providers", []) or []
    if not providers:
        raise ValueError("尚未配置任何 AI 提供商，请先到设置页完成配置。")
    pid = provider_id or config.get("ai.active_provider_id", "")
    provider = next((p for p in providers if p.get("id") == pid), None) or providers[0]
    chosen = model or config.get("ai.active_model", "") or provider.get("default_model", "")
    if not chosen:
        raise ValueError("尚未选择模型，请先到设置页获取并选择默认模型。")
    return provider, chosen


def _limits() -> dict:
    return config.get("tool_limits", {}) or {}


def _check_allowed(name: str, limits: dict) -> str:
    """返回空串表示允许，否则返回拒绝原因。`stop` 是控制信号，永远放行。"""
    if name == STOP_TOOL:
        return ""
    # 检查 tool_toggles 开关
    import config
    toggles = config.get("tool_toggles", {}) or {}
    if toggles.get(name) is False:
        return "工具 `{0}` 已被停用（可在设置页重新启用）".format(name)
    if not limits.get("enabled", True):
        return ""
    allowed = limits.get("allowed_tools") or []
    if allowed and name not in allowed:
        return "工具 `{0}` 不在允许列表中（允许: {1}）".format(name, ", ".join(allowed))
    denied = limits.get("denied_tools") or []
    if name in denied:
        return "工具 `{0}` 已被禁用".format(name)
    return ""


async def _dispatch(name: str, arguments: dict) -> dict:
    if name.startswith("mcp__"):
        return await mcp_manager.call_tool(name, arguments)
    return await tool_loader.call_tool(name, arguments)


PARSE_RETRY_LIMIT = 3

PARSE_ERROR_GUIDE = (
    "请重新输出一个严格合法的 JSON 对象：\n"
    "  1) 字符串里的换行必须写成 \\n，制表符写成 \\t；\n"
    "  2) 只能用半角双引号 \"，不要用中文引号「」或 “ ”；\n"
    "  3) 内容里要出现的双引号必须写成 \\\"，不要直接输出裸引号；\n"
    "  4) 不要有尾逗号、注释，也不要用 Markdown 代码块包裹；\n"
    "  5) content 再长也必须保持单行 JSON 字符串。"
)


def _tool_message(tool_call_id: str, output: str, images: list) -> dict:
    """组装回灌给模型的 tool 消息；带图片时用多模态 content 数组。"""

    text = str(output or "")[:20000]
    if images:
        parts: list = [{"type": "text", "text": text}]
        for img in images[:4]:
            url = f"data:{img.get('media_type', 'image/png')};base64,{img.get('data', '')}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
        return {"role": "tool", "tool_call_id": tool_call_id, "content": parts}
    return {"role": "tool", "tool_call_id": tool_call_id, "content": text}


def build_messages_from_history(history, user_input: str, enabled_tool_names=None) -> list:
    """把前端保存的历史消息转换为可传给模型的 OpenAI 消息列表。

    配对规则：优先用 tool_call_id；老数据或正文调用可能缺 id，此时按「工具名 + 顺序」
    兜底配对。只有能配对的 assistant.tool_calls + tool_results 且工具仍可用时才重放；
    未配对或工具已被禁用的历史工具调用降级为普通 assistant 文本，避免把残缺/不可执行的
    tool 消息发给模型。
    """

    allowed_names = set(enabled_tool_names or [])
    messages: list = []
    for item in history:
        if not isinstance(item, dict):
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant"):
            continue
        if not (content or item.get("tool_calls") or item.get("tool_results")):
            continue
        if role == "assistant" and (item.get("tool_calls") or item.get("tool_results")):
            results = [r for r in (item.get("tool_results") or []) if isinstance(r, dict)]
            by_id = {}
            for r in results:
                rid = str(r.get("tool_call_id") or "")
                if rid:
                    by_id[rid] = r
            used: set = set()
            paired: list[tuple[str, dict, str]] = []
            for pos, tc in enumerate(item.get("tool_calls") or []):
                if not isinstance(tc, dict):
                    continue
                tc_id = str(tc.get("id") or "")
                tc_name = str(tc.get("name") or "")
                if allowed_names and tc_name not in allowed_names:
                    continue
                result = by_id.get(tc_id) if tc_id else None
                result_key: object = tc_id if tc_id else None
                if result is None:
                    # 兜底：按工具名找尚未配对的 result（兼容无 id 的历史数据）
                    for i, r in enumerate(results):
                        if i in used:
                            continue
                        if str(r.get("tool") or "") == tc_name:
                            result = r
                            result_key = i
                            break
                if result is None:
                    # 再兜底：按出现顺序取第一个未配对的 result
                    for i, r in enumerate(results):
                        if i not in used:
                            result = r
                            result_key = i
                            break
                if result is None:
                    continue
                used.add(result_key)
                replay_id = tc_id or "call_{0}".format(pos + 1)
                paired.append((replay_id, tc, str(result.get("output") or "")))
            if paired:
                messages.append({
                    "role": role,
                    "content": content if isinstance(content, str) and content else None,
                    "tool_calls": [
                        {
                            "id": rid,
                            "type": "function",
                            "function": {
                                "name": str(tc.get("name") or ""),
                                "arguments": json.dumps(tc.get("arguments") or {}, ensure_ascii=False),
                            },
                        }
                        for rid, tc, _output in paired
                    ],
                })
                for rid, _tc, output in paired:
                    messages.append(_tool_message(rid, output, []))
                continue
        messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": user_input})
    return messages


async def _ask_and_wait(outcome: dict) -> str:
    """ask_followup_question：挂起等待用户回答，返回回答文本。"""

    question = outcome.get("question") or {}
    return await interaction.wait(question.get("id", ""), int(question.get("timeout", 600)))


def _format_results(results: list) -> str:
    lines = ["[工具执行结果]"]
    has_parse_error = False
    for item in results:
        flag = "成功" if item.get("ok") else "失败"
        if item.get("parse_error"):
            has_parse_error = True
            flag = "未执行（JSON 解析失败）"
        lines.append("- 工具 `{0}`：{1}".format(item["tool"], flag))
        lines.append("  参数: {0}".format(json.dumps(item.get("arguments", {}), ensure_ascii=False)[:500]))
        lines.append("  输出: {0}".format(str(item.get("output", ""))[:6000]))
        for img in (item.get("images") or [])[:1]:
            lines.append("  图片: {0}（已读取；正文调用协议无法回灌图像，"
                         "如需模型查看请改用函数调用或描述关键内容）".format(img.get("media_type", "image")))
    if has_parse_error:
        lines.append("注意：上述工具调用因为 JSON 不合法而**没有被执行**，请修正格式后重发。")
        lines.append(PARSE_ERROR_GUIDE)
    lines.append("请根据以上结果决定下一步（继续调用工具，或给出最终答复）。")
    if any(item.get("stop_task") for item in results):
        lines.append("你已调用 `{0}`，本轮交互到此结束，不会再回灌新的指令。".format(STOP_TOOL))
    return "\n".join(lines)


async def run_chat(user_input, history=None, provider_id="", model="", skill_names=None, mode="", hook=None):
    """执行一轮完整对话，产出事件字典流。

    `skill_names`:
      - 列表 → 按指定技能加载
      - None → 自动选择（调用 skill_selector）
    `mode="minimal"` 极简模式：系统提示词 ≤15 字；只暴露终端执行工具 + stop（介绍各 ≤15 字）；
      每轮最多 1 次工具调用；不加载技能（即使请求里指定了 skills）。
    `hook` 可选：``resume()`` / ``checkpoint(state)`` / ``clear()``。传入后每轮开始
      写一次状态快照；若进程是被崩溃重拉的新 worker，``resume()`` 返回快照，本函数
      从该轮断点自动续跑（跳过技能选择与 start 事件，复用快照里的 messages）。
    """
    import copy
    import skill_selector

    resume = hook.resume() if hook is not None else None
    resumed = bool(resume)
    if resumed:
        provider_id = str(resume.get("provider_id") or "")
        model = str(resume.get("model") or "")
        mode = str(resume.get("mode") or "")
        skill_names = resume.get("skill_names")
        user_input = str(resume.get("user_input") or "")

    minimal = str(mode).strip().lower() == "minimal"
    history = history or []
    limits = (resume.get("limits") if resumed and isinstance(resume.get("limits"), dict)
              else _limits())
    enabled = limits.get("enabled", True)
    max_rounds = int(limits.get("max_rounds", 25)) if enabled else 200
    max_total = int(limits.get("max_total_calls", 60)) if enabled else 100000
    max_per_round = 1 if minimal else (int(limits.get("max_calls_per_round", 10)) if enabled else 1000)

    provider, chosen_model = resolve_provider(provider_id, model)
    if resumed:
        chosen_model = str(resume.get("chosen_model") or chosen_model)
    else:
        await mcp_manager.refresh_prompt()
    model_type = (str(resume.get("model_type") or "") if resumed else "") or \
        ai_client.model_type_of(provider, chosen_model)

    # 技能路由：用户明确指定 → 直接用；未指定 → 独立模型请求选择，并由用户确认
    # 续跑时技能已确定，绝不再调 skill_selector（会额外请求模型并弹出确认卡片）
    pending_skill_question = None
    if resumed:
        selected_skills = [str(s) for s in (resume.get("selected_skills") or [])]
        skill_note = str(resume.get("skill_note") or "")
    elif minimal:
        # 极简模式不加载任何技能，也不发起技能选择/确认请求
        selected_skills = []
        skill_note = "极简模式：不加载技能"
    elif skill_names is not None:
        selected_skills = [s for s in skill_names if str(s).strip()]
        skill_note = "用户指定技能: " + (", ".join(selected_skills) if selected_skills else "（无）")
    else:
        sel = await skill_selector.select_skills(user_input, provider_id, model)
        suggested = [s for s in (sel.get("skills") or []) if str(s).strip()]
        base_note = sel.get("note", "")
        options = []
        if suggested:
            options.append({
                "label": "使用推荐技能",
                "description": "加载: " + ", ".join(suggested),
            })
        options.append({
            "label": "不加载技能",
            "description": "仅使用系统提示词和工具，不注入任何技能文档",
        })
        options.append({
            "label": "加载全部技能",
            "description": "注入 skills/ 下全部技能（提示词会很长，不推荐）",
        })
        selected_skills = suggested
        skill_note = (base_note + "；" if base_note else "") + "等待用户确认技能选择"
        pending_skill_question = {
            "suggested": suggested,
            "base_note": base_note,
            "question": {
                "id": interaction.create_question(
                    "自动选择的技能为：{0}。是否按此加载？".format(", ".join(suggested) if suggested else "（无）"),
                    options,
                    multi_select=False,
                ),
                "question": "自动选择的技能为：{0}。是否按此加载？".format(", ".join(suggested) if suggested else "（无）"),
                "options": options,
                "multi_select": False,
                "timeout": 600,
            },
        }

    started = float(resume.get("started") or 0) if resumed else time.time()
    start_event = {
        "event": "start",
        "session_id": uuid.uuid4().hex[:12],
        "provider": provider.get("name") or provider.get("id"),
        "model": chosen_model,
        "model_type": model_type,
        "mode": "minimal" if minimal else "normal",
        "workspace": str(config.workspace_dir()),
        "skills": selected_skills,
        "skill_note": skill_note,
        "limits": {
            "max_rounds": max_rounds,
            "max_total_calls": max_total,
            "max_calls_per_round": max_per_round,
        },
    }
    if not resumed:
        yield start_event

    if pending_skill_question:
        q = pending_skill_question["question"]
        yield {"event": "question", "tool": "skill_selector", "question": q}
        answer = await interaction.wait(q["id"], int(q.get("timeout", 600)))
        suggested = pending_skill_question["suggested"]
        base_note = pending_skill_question["base_note"]
        if "不加载" in answer:
            selected_skills = []
            skill_note = "用户确认：不加载技能"
        elif "加载全部" in answer:
            selected_skills = skill_loader.skill_names()
            skill_note = "用户确认：加载全部技能"
        else:
            selected_skills = suggested
            skill_note = "用户确认：使用推荐技能" + (" (" + ", ".join(suggested) + ")" if suggested else "（无）")
        if base_note:
            skill_note = base_note + "；" + skill_note
        # 更新前端显示的技能状态
        start_event = dict(start_event)
        start_event["skills"] = selected_skills
        start_event["skill_note"] = skill_note
        yield start_event

    # 极简模式：系统提示词只给核心 Agent 身份 + 工具调用协议，不附加工作区目录清单
    if resumed:
        system = str(resume.get("system") or "")
    else:
        system = prompt_builder.build_system_prompt(skill_names=selected_skills, minimal=minimal)
        if not minimal:
            system += "\n\n" + prompt_builder.build_user_context()

    with ChangeCollector() as collector:
        resume_changes = list(resume.get("changes") or []) if resumed else []
        total_calls = int(resume.get("total_calls") or 0) if resumed else 0
        parse_streak = int(resume.get("parse_streak") or 0) if resumed else 0
        idle_streak = int(resume.get("idle_streak") or 0) if resumed else 0
        stop_reason = "completed"
        stop_detail = ""
        all_enabled_tools_by_name = {t["name"]: t for t in tool_loader.list_enabled_tools()}
        replay_tool_names = ({MINIMAL_MODE_TOOL, STOP_TOOL} if minimal
                             else set(all_enabled_tools_by_name.keys()) | {STOP_TOOL})
        if resumed:
            # 恢复运行状态：用快照里的 messages / tools，跳过所有初始化期模型请求
            tools = list(resume.get("tools") or [])
            enabled_tool_names = set(resume.get("enabled_tool_names") or [])
            dynamic_tool_names = set(resume.get("dynamic_tool_names") or [])
            history_tool_names = set(resume.get("history_tool_names") or [])
            messages = [dict(m) for m in resume["messages"]]
        else:
            # 构建 OpenAI function calling 所需的 tools schema（失败则降级为正文调用）
            # 默认只暴露常用工具，其余工具通过 load_tools 按需加载；
            # 极简模式只暴露终端执行工具 + stop（介绍各 ≤15 字），且无法用 load_tools 扩展。
            tools = []
            enabled_tool_names = set()
            dynamic_tool_names = set()
            history_tool_names = set()
            if config.get("ai.use_function_calling", True):
                try:
                    all_enabled_tools_by_name = {t["name"]: t for t in tool_loader.list_enabled_tools()}
                    if minimal:
                        exec_tool = all_enabled_tools_by_name.get(MINIMAL_MODE_TOOL)
                        builtin = ([dict(exec_tool, description=MINIMAL_TOOL_DESCRIPTIONS[MINIMAL_MODE_TOOL])]
                                   if exec_tool else [])
                        mcp_tools = []
                        # 复制一份，避免改写全局 STOP_FUNCTION 影响普通模式
                        stop_function = {
                            "type": "function",
                            "function": dict(function_tools.STOP_FUNCTION["function"],
                                             description=MINIMAL_TOOL_DESCRIPTIONS[STOP_TOOL]),
                        }
                    else:
                        builtin = tool_loader.list_default_exposed_tools()
                        mcp_tools = await mcp_manager.list_all_tools()
                        toggles = config.get("tool_toggles", {}) or {}
                        mcp_tools = [t for t in mcp_tools if toggles.get(t.get("name", ""), True) is not False]
                        stop_function = function_tools.STOP_FUNCTION
                    dynamic_tool_names = {t["name"] for t in builtin}
                    tools = function_tools.build_function_tools(builtin, mcp_tools, [stop_function])
                    enabled_tool_names = {t.get("function", {}).get("name") for t in tools if t.get("function", {}).get("name")}
                    # 历史重放允许所有启用工具，避免动态加载过的工具调用在下一轮被降级为纯文本
                    history_tool_names = replay_tool_names | {
                        str(t.get("name") or "") for t in mcp_tools if t.get("name")
                    }
                except Exception as exc:  # noqa: BLE001
                    print("[runtime] 构建函数工具失败，降级为正文调用: " + str(exc))
                    tools = []
                    dynamic_tool_names = set()
                    enabled_tool_names = set()
                    history_tool_names = replay_tool_names
            else:
                history_tool_names = replay_tool_names
            messages = [{"role": "system", "content": system}]
            if tools:
                messages.extend(build_messages_from_history(history, user_input, enabled_tool_names=history_tool_names))
            else:
                messages.extend(build_messages_from_history(history, user_input))
        async def _request_once(model_id):
            """对指定模型请求一次；返回 (事件, 正文, 思考, 工具调用, 状态码错误, 致命错误)。

            429 退避耗尽或非 2xx 由 ai_client.AIError 带状态码抛出，交外层决定是否切换
            模型；其它流式异常保持原有「流式 → 一次性返回」回退。失败时的事件先缓存，
            切换模型后丢弃，避免把半成品输出推给前端。
            """
            events = []
            text = ""
            thoughts = ""
            calls = []
            status_error = None
            fatal_error = None
            stream_error = ""
            try:
                async for item in ai_client.stream_chat(provider, model_id, messages,
                                                        tools=tools or None):
                    kind = item.get("type")
                    chunk = str(item.get("content") or "")
                    if kind == "thinking_delta":
                        thoughts += chunk
                        events.append({"event": "thinking", "content": chunk, "delta": True})
                    elif kind == "content_delta":
                        text += chunk
                        events.append({"event": "delta", "content": chunk})
                    elif kind == "tool_calls":
                        calls = item.get("calls") or []
            except ai_client.AIError as exc:
                status_error = exc
            except Exception as exc:  # noqa: BLE001
                stream_error = str(exc)
                try:
                    text, thoughts, calls = await ai_client.chat(
                        provider, model_id, messages, tools=tools or None)
                    if text:
                        events.append({"event": "delta", "content": text})
                    events.append({"event": "fallback",
                                   "message": "流式不可用，已回退为一次性返回: " + stream_error})
                except ai_client.AIError as exc2:
                    status_error = exc2
                except Exception as exc2:  # noqa: BLE001
                    fatal_error = exc2
                    events.append({"event": "error", "message": str(exc2) or stream_error})
            return events, text, thoughts, calls, status_error, fatal_error

        start_round = max(1, int(resume.get("round_index") or 1)) if resumed else 1
        for round_index in range(start_round, max_rounds + 1):
            # 自动压缩：纯代码裁剪，达到设定长度/占比才触发；不额外调用模型。
            # 必须在 AI 请求之前原地替换 messages（闭包引用同一对象），快照也写压缩后的。
            compressed = context_compressor.maybe_compress(messages)
            if compressed.get("applied"):
                yield {"event": "limit", "message": context_compressor.describe(compressed)}
                print("[compression] " + context_compressor.describe(compressed))
            if hook is not None:
                # 断点 = 本轮 AI 请求之前。崩溃重拉后从这里重新请求模型、
                # 重新执行本轮工具；已回灌到 messages 的历史轮次不会重跑。
                hook.checkpoint({
                    "compression": compressed,
                    "round_index": round_index,
                    "messages": copy.deepcopy(messages),
                    "total_calls": total_calls,
                    "idle_streak": idle_streak,
                    "parse_streak": parse_streak,
                    "chosen_model": chosen_model,
                    "model_type": model_type,
                    "provider_id": provider_id,
                    "model": model,
                    "user_input": user_input,
                    "workspace": str(config.workspace_dir()),
                    "mode": mode,
                    "skill_names": skill_names,
                    "selected_skills": selected_skills,
                    "skill_note": skill_note,
                    "system": system,
                    "limits": limits,
                    "started": started,
                    "tools": copy.deepcopy(tools),
                    "enabled_tool_names": sorted(enabled_tool_names),
                    "dynamic_tool_names": sorted(dynamic_tool_names),
                    "history_tool_names": sorted(history_tool_names),
                    "changes": collector.snapshot() or resume_changes,
                })
            yield {"event": "round", "index": round_index}
            content = ""
            reasoning = ""
            tool_calls = []
            # 故障切换：当前模型 + fallback 列表里的下一个模型（按列表顺序，走完为止）
            attempts = [chosen_model] + ai_client.fallback_model_candidates(provider, chosen_model)
            round_failed = False
            for attempt_idx, attempt_model in enumerate(attempts):
                events, content, reasoning, tool_calls, status_error, fatal_error = (
                    await _request_once(attempt_model))
                if status_error is not None or fatal_error is not None:
                    if status_error is not None and attempt_idx + 1 < len(attempts):
                        next_model = attempts[attempt_idx + 1]
                        status = int(getattr(status_error, "status", 0) or 0)
                        yield {
                            "event": "model_switched",
                            "from": attempt_model,
                            "to": next_model,
                            "status": status,
                            "reason": ("HTTP {0}".format(status) if status
                                       else str(status_error)),
                        }
                        chosen_model = next_model
                        model_type = ai_client.model_type_of(provider, chosen_model)
                        continue
                    for ev in events:
                        yield ev
                    if status_error is not None:
                        yield {"event": "error", "message": str(status_error)}
                    stop_reason = "error"
                    round_failed = True
                    break
                for ev in events:
                    yield ev
                break
            if round_failed:
                break

            if reasoning:
                yield {"event": "thinking_done", "content": reasoning}

            # 解析原生（OpenAI function calling）工具调用
            native_calls = []
            for tc in (tool_calls or []):
                fn = tc.get("function") or {}
                name = fn.get("name", "")
                raw_args = fn.get("arguments") or ""
                try:
                    args = json.loads(raw_args) if raw_args.strip() else {}
                except (json.JSONDecodeError, ValueError):
                    args = {"__raw__": raw_args}
                native_calls.append({
                    "id": tc.get("id") or "call_{0}".format(uuid.uuid4().hex[:12]),
                    "name": name,
                    "arguments": args,
                    "raw_args": raw_args,
                })

            segments = tool_parser.parse_segments(content)
            inline_calls = [seg for seg in segments if seg["type"] == "tool_call"]
            broken = [seg for seg in segments if seg["type"] == "tool_call_error"]
            for i, seg in enumerate(inline_calls):
                seg["tool_call_id"] = "inline_{0}_{1}".format(round_index, i)
            for nc in native_calls:
                segments.append({"type": "tool_call", "tool": nc["name"],
                                 "arguments": nc["arguments"], "thought": "", "raw": nc["raw_args"],
                                 "tool_call_id": str(nc.get("id") or "")})

            yield {
                "event": "message",
                "round": round_index,
                "segments": segments,
                "tool_calls": len(native_calls) + len(inline_calls),
                "parse_errors": len(broken),
                "raw": content,
            }

            # ---- 路径一：原生 function calling ----
            if native_calls:
                idle_streak = 0
                messages.append({
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": [
                        {"id": nc["id"], "type": "function",
                         "function": {"name": nc["name"], "arguments": nc["raw_args"]}}
                        for nc in native_calls
                    ],
                })
                tool_messages = []
                round_calls = 0
                stopped = False
                for nc in native_calls:
                    name = nc["name"]
                    call_id = str(nc.get("id") or "")
                    # 密钥栏：只把占位符版参数发给前端/事件流/会话文件，
                    # 真实值仅在 _dispatch 调用时出现。每次派发前重新读配置。
                    res = secret_vault.resolve_arguments(nc["arguments"])
                    args = res.display
                    resolved_args = res.resolved
                    # 每个调用都先发 tool_start，便于后端按 id 完整收集 tool_calls
                    yield {"event": "tool_start", "tool": name, "arguments": args,
                           "thought": "", "tool_call_id": call_id}
                    if res.missing:
                        msg = secret_vault.missing_message(res.missing)
                        tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": msg})
                        yield {"event": "tool_end", "tool": name, "arguments": args,
                               "tool_call_id": call_id, "ok": False, "output": msg}
                        continue
                    deny = _check_allowed(name, limits)
                    if deny:
                        tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": deny})
                        yield {"event": "tool_end", "tool": name, "arguments": args,
                               "tool_call_id": call_id, "ok": False, "output": deny}
                        continue
                    is_stop = name == STOP_TOOL
                    if not is_stop:
                        if total_calls >= max_total:
                            msg = "已达到本会话工具调用总上限 {0} 次，停止调用并给出总结。".format(max_total)
                            tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": msg})
                            yield {"event": "tool_end", "tool": name, "arguments": args,
                                   "tool_call_id": call_id, "ok": False, "output": msg}
                            continue
                        if round_calls >= max_per_round:
                            msg = "本轮工具调用次数已达上限 {0} 次。".format(max_per_round)
                            tool_messages.append({"role": "tool", "tool_call_id": call_id, "content": msg})
                            yield {"event": "tool_end", "tool": name, "arguments": args,
                                   "tool_call_id": call_id, "ok": False, "output": msg}
                            continue
                        total_calls += 1
                        round_calls += 1
                    outcome = await _dispatch(name, resolved_args)
                    outcome = dict(outcome)
                    outcome["tool"] = name
                    outcome["arguments"] = args

                    # 交互式提问：先推送问题卡片，再挂起等待用户点击选项
                    if outcome.get("question"):
                        question = outcome["question"]
                        yield {"event": "question", "tool": name, "question": question}
                        answer = await _ask_and_wait(outcome)
                        outcome["output"] = "用户的选择: {0}".format(answer)

                    # 工具输出/错误回显统一脱敏，避免真实密钥顺着重放/快照泄漏
                    outcome["output"] = secret_vault.mask_text(
                        str(outcome.get("output", ""))[:20000])
                    yield {
                        "event": "tool_end",
                        "tool": name,
                        "arguments": args,
                        "tool_call_id": call_id,
                        "ok": bool(outcome.get("ok", True)),
                        "output": outcome["output"],
                    }
                    yield {"event": "changes", "changes": collector.snapshot()}
                    tool_messages.append(_tool_message(
                        call_id, outcome.get("output", ""), outcome.get("images") or []))

                    # load_tools: 按需把已加载工具加入本轮后续可用的 function schemas
                    if name == "load_tools":
                        for tname in (outcome.get("loaded_tools") or []):
                            tname = str(tname).strip()
                            item = all_enabled_tools_by_name.get(tname)
                            if not item or tname in dynamic_tool_names:
                                continue
                            tools.append(function_tools.tool_to_function(item))
                            enabled_tool_names.add(tname)
                            dynamic_tool_names.add(tname)

                    if outcome.get("stop_task"):
                        stopped = True
                        stop_detail = str(args.get("reason") or outcome.get("reason") or "").strip()
                        break
                messages.extend(tool_messages)
                yield {"event": "round_done", "index": round_index, "calls": total_calls,
                       "elapsed_ms": int((time.time() - started) * 1000)}
                if stopped:
                    stop_reason = "stopped"
                    yield {"event": "stopped", "reason": stop_detail,
                           "message": "模型已调用 `stop` 结束本次任务。" + (" 说明: " + stop_detail if stop_detail else "")}
                    break
                continue

            # ---- 路径二：正文调用（兼容模型未走 function calling） ----
            messages.append({"role": "assistant", "content": content})

            if not inline_calls and not broken:
                idle_streak += 1
                if idle_streak >= IDLE_PUSH_LIMIT:
                    stop_reason = "idle"
                    stop_detail = IDLE_GIVE_UP.format(idle_streak)
                    yield {"event": "limit", "message": stop_detail}
                    break
                messages.append({"role": "user", "content": IDLE_PUSH_TEMPLATE})
                yield {"event": "round_done", "index": round_index, "calls": 0,
                       "elapsed_ms": int((time.time() - started) * 1000)}
                continue
            idle_streak = 0

            results = []

            # 形似工具调用但 JSON 非法：回灌错误，让模型修正后重试
            for seg_index, seg in enumerate(broken):
                name = seg.get("tool") or "(未识别)"
                output = "{0}\n\n{1}".format(seg["error"], PARSE_ERROR_GUIDE)
                call_id = "parse_{0}_{1}".format(round_index, seg_index)
                results.append({"tool": name, "arguments": {}, "ok": False,
                                "output": output, "parse_error": True})
                yield {"event": "tool_start", "tool": name, "arguments": {},
                       "thought": "JSON 解析失败，未执行", "tool_call_id": call_id}
                yield {"event": "parse_error", "tool": name, "error": seg["error"],
                       "raw": seg["raw"][:2000], "tool_call_id": call_id}
                yield {"event": "tool_end", "tool": name, "arguments": {},
                       "tool_call_id": call_id, "ok": False, "output": output}

            parse_streak = parse_streak + 1 if (broken and not inline_calls) else 0
            if parse_streak >= PARSE_RETRY_LIMIT:
                yield {"event": "limit",
                       "message": "连续 {0} 轮工具调用 JSON 无法解析，已停止本轮，请检查模型输出格式。".format(parse_streak)}
                stop_reason = "parse_failed"
                break

            round_calls = 0
            stopped = False
            for call_index, call in enumerate(inline_calls):
                name = call["tool"]
                call_id = "inline_{0}_{1}".format(round_index, call_index)
                # 密钥栏：与函数调用路径同一套解析，真实值只进 _dispatch
                res = secret_vault.resolve_arguments(call["arguments"])
                args = res.display
                resolved_args = res.resolved
                yield {"event": "tool_start", "tool": name, "arguments": args,
                       "thought": call.get("thought", ""), "tool_call_id": call_id}
                if res.missing:
                    msg = secret_vault.missing_message(res.missing)
                    results.append({"tool": name, "arguments": args, "ok": False, "output": msg})
                    yield {"event": "tool_end", "tool": name, "arguments": args,
                           "tool_call_id": call_id, "ok": False, "output": msg}
                    continue
                deny = _check_allowed(name, limits)
                if deny:
                    results.append({"tool": name, "arguments": args, "ok": False, "output": deny})
                    yield {"event": "tool_end", "tool": name, "arguments": args,
                           "tool_call_id": call_id, "ok": False, "output": deny}
                    continue
                is_stop = name == STOP_TOOL
                if not is_stop:
                    if total_calls >= max_total:
                        msg = "已达到本会话工具调用总上限 {0} 次，停止调用并给出总结。".format(max_total)
                        results.append({"tool": name, "arguments": args, "ok": False, "output": msg})
                        yield {"event": "tool_end", "tool": name, "arguments": args,
                               "tool_call_id": call_id, "ok": False, "output": msg}
                        continue
                    if round_calls >= max_per_round:
                        msg = "本轮工具调用次数已达上限 {0} 次。".format(max_per_round)
                        results.append({"tool": name, "arguments": args, "ok": False, "output": msg})
                        yield {"event": "tool_end", "tool": name, "arguments": args,
                               "tool_call_id": call_id, "ok": False, "output": msg}
                        continue
                    total_calls += 1
                    round_calls += 1
                outcome = await _dispatch(name, resolved_args)
                outcome = dict(outcome)
                outcome["tool"] = name
                outcome["arguments"] = args
                if call.get("repaired"):
                    outcome["output"] = "（你输出的 JSON 格式有误，已自动修复后执行；下次请严格合法）\n{0}".format(
                        outcome.get("output", ""))

                # 交互式提问：推送问题卡片并挂起等待用户回答
                if outcome.get("question"):
                    question = outcome["question"]
                    yield {"event": "question", "tool": name, "question": question}
                    answer = await _ask_and_wait(outcome)
                    outcome["output"] = "用户的选择: {0}".format(answer)

                outcome["output"] = secret_vault.mask_text(
                    str(outcome.get("output", ""))[:20000])
                results.append(outcome)
                yield {
                    "event": "tool_end",
                    "tool": name,
                    "arguments": args,
                    "tool_call_id": call_id,
                    "ok": bool(outcome.get("ok", True)),
                    "output": outcome["output"],
                }
                yield {"event": "changes", "changes": collector.snapshot()}

                if name == "load_tools":
                    for tname in (outcome.get("loaded_tools") or []):
                        tname = str(tname).strip()
                        item = all_enabled_tools_by_name.get(tname)
                        if not item or tname in dynamic_tool_names:
                            continue
                        tools.append(function_tools.tool_to_function(item))
                        enabled_tool_names.add(tname)
                        dynamic_tool_names.add(tname)

                if outcome.get("stop_task"):
                    stopped = True
                    stop_detail = str(args.get("reason") or outcome.get("reason") or "").strip()
                    break

            messages.append({"role": "user", "content": _format_results(results)})
            yield {"event": "round_done", "index": round_index, "calls": total_calls, "elapsed_ms": int((time.time() - started) * 1000)}
            if stopped:
                stop_reason = "stopped"
                yield {"event": "stopped", "reason": stop_detail,
                       "message": "模型已调用 `stop` 结束本次任务。" + (" 说明: " + stop_detail if stop_detail else "")}
                break
        else:
            stop_reason = "max_rounds"
            yield {"event": "limit", "message": "已达到最大交互轮数 {0}，请让用户继续追问。".format(max_rounds)}

    # 对话结束：唤醒所有仍挂起的提问，避免工具永远等待
    interaction.cancel_all("对话已结束")

    yield {
        "event": "end",
        "reason": stop_reason,
        "detail": stop_detail,
        "model": chosen_model,
        "calls": total_calls,
        "changes": collector.snapshot() or resume_changes,
        "elapsed_ms": int((time.time() - started) * 1000),
    }
    # 正常跑完才清除快照；异常/进程崩溃时故意保留，供重拉后的 worker 自动续跑。
    if hook is not None:
        hook.clear()
