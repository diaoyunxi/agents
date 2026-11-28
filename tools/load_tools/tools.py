"""按需加载工具详细信息：默认只暴露少量常用工具，其余工具通过本工具获取 schema/说明后再调用。"""

from __future__ import annotations

from tools import loader


NAME = "load_tools"
DESCRIPTION = "加载工具的详细说明和参数 schema。默认只暴露常用工具；需要其它工具时先调用本工具获取详情。"
PARAMETERS = {
    "type": "object",
    "properties": {
        "names": {
            "type": "array",
            "items": {"type": "string"},
            "description": "要加载的工具名列表，如 [\"git_ops\", \"docker_manage\"]",
        },
        "query": {
            "type": "string",
            "description": "可选，按关键词检索工具名/说明（当你不确定工具名时使用）",
        },
        "limit": {
            "type": "integer",
            "description": "query 检索时最多返回条数，默认 8",
        },
    },
    "required": [],
}


def _tool_detail(item: dict) -> str:
    status = "可用" if item.get("enabled", True) else "已停用/缺能力"
    lines = [
        f"## {item['name']}",
        f"- 状态: {status}",
        f"- 描述: {item.get('description', '')}",
        "- 参数 schema:",
        "```json",
        loader.json_dumps(item.get("parameters", {})),
        "```",
        "- 文档:",
        (item.get("doc") or "").strip() or "(无)",
    ]
    missing = item.get("capability_missing") or []
    if missing:
        lines.append(f"- 缺少能力: {', '.join(missing)}")
    return "\n".join(lines)


def run(names=None, query: str = "", limit: int = 8) -> dict:
    names = names or []
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",") if n.strip()]
    names = [str(n).strip() for n in names if str(n).strip()]
    query = str(query or "").strip()

    all_tools = loader.list_tools()
    by_name = {t["name"]: t for t in all_tools}

    selected = []
    unknown = []
    for name in names:
        item = by_name.get(name)
        if item:
            selected.append(item)
        else:
            unknown.append(name)

    if query and not selected:
        # 简单关键词检索，复用 tool_search 的思路但返回详情
        terms = [t for t in __import__("re").split(r"[\s,，]+", query) if t]
        scored = []
        for t in all_tools:
            hay = f"{t['name']} {t.get('description', '')} {t.get('doc', '')}".lower()
            score = sum(2 for term in terms if term.lower() in hay)
            if score:
                scored.append((score, t))
        scored.sort(key=lambda x: (-x[0], x[1]["name"]))
        selected = [t for _, t in scored[: max(1, min(int(limit or 8), 20))]]

    if not selected and not unknown:
        available = [t["name"] for t in all_tools if t.get("enabled", True)]
        return {
            "output": "请提供 names 或 query。当前可用工具: " + ", ".join(available),
        }

    parts = []
    if selected:
        parts.append(f"已加载 {len(selected)} 个工具的详细信息。后续可直接通过 function calling 调用这些工具（如果它们已启用）。\n")
        for item in selected:
            parts.append(_tool_detail(item))
            parts.append("")
    if unknown:
        parts.append("未找到工具: " + ", ".join(unknown))
        parts.append("可用工具: " + ", ".join(sorted(by_name.keys())))

    return {
        "output": "\n".join(parts).strip(),
        "loaded_tools": [t["name"] for t in selected],
    }
