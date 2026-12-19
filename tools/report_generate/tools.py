"""生成结构化 Markdown 报告并写入工作区文件（无额外依赖）。"""

from __future__ import annotations

import datetime
import os
import uuid
from pathlib import Path

from common import SandboxError, record_change, relative, resolve_path

NAME = "report_generate"
DESCRIPTION = "把已收集到的信息组织成结构化 Markdown 报告并保存到工作区（可含标题/要点/表格/结论）"
PARAMETERS = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "报告标题"},
        "sections": {
            "type": "array",
            "description": "报告章节数组，每项 {\"heading\": \"章节名\", \"content\": \"内容（支持 Markdown）\"}",
            "items": {
                "type": "object",
                "properties": {
                    "heading": {"type": "string", "description": "章节标题"},
                    "content": {"type": "string", "description": "章节正文（Markdown）"},
                },
                "required": ["heading", "content"],
            },
        },
        "conclusion": {"type": "string", "description": "结论/建议（可选，Markdown）"},
        "outputPath": {"type": "string", "description": "输出文件路径（相对工作区），默认 report_YYYYMMDD-HHMMSS.md"},
    },
    "required": ["title", "sections"],
}


def _safe_write(out_rel: str, body: str) -> Path:
    """在工作区内创建目录并写文件，任何一级父目录或目标为符号链接时直接失败。

    逐层使用 dir_fd + O_NOFOLLOW，避免「校验后、写入前」父目录被替换成
    指向工作区外的符号链接（TOCTOU）导致越界写入。
    """

    root = resolve_path(".")
    parts = Path(out_rel).parts
    if not parts or parts[0] in ("/", "\\"):
        raise SandboxError(f"路径 `{out_rel}` 超出工作区 `{root}` 范围，已拒绝。")
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            if part in ("", ".", ".."):
                raise SandboxError(f"路径 `{out_rel}` 超出工作区 `{root}` 范围，已拒绝。")
            try:
                os.mkdir(part, dir_fd=dir_fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        fd = os.open(
            parts[-1],
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
            0o644,
            dir_fd=dir_fd,
        )
        try:
            data = body.encode("utf-8")
            while data:
                data = data[os.write(fd, data):]
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    return root.joinpath(*parts)


def run(title: str, sections: list, conclusion: str = "", outputPath: str = "") -> dict:
    title = (title or "").strip()
    if not title:
        return {"ok": False, "output": "title 不能为空"}
    if not isinstance(sections, list) or not sections:
        return {"ok": False, "output": "sections 不能为空（至少 1 个章节）"}

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    # 同一秒内的两次调用也必须得到不同的文件名，避免互相覆盖
    out_rel = (outputPath or "").strip() or f"report_{stamp}_{uuid.uuid4().hex[:8]}.md"
    # 与其它文件工具一致：路径必须解析到工作区内，绝对路径 / .. 越界一律拒绝
    try:
        resolve_path(out_rel)
    except SandboxError as exc:
        return {"ok": False, "output": str(exc)}

    lines = [f"# {title}", "", f"> 生成时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", ""]
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading", "") or "").strip()
        content = str(sec.get("content", "") or "").strip()
        lines += [f"## {heading or '（未命名章节）'}", "", content, ""]
    if (conclusion or "").strip():
        lines += ["## 结论与建议", "", conclusion.strip(), ""]
    body = "\n".join(lines).rstrip() + "\n"

    try:
        target = _safe_write(out_rel, body)
    except (OSError, SandboxError) as exc:
        return {"ok": False, "output": f"写入失败: {out_rel}（{exc}）"}
    record_change(target, "create")
    return {"output": f"已生成报告 {relative(target)}（{len(sections)} 章节，{len(body)} 字符）"}


__all__ = ["run", "NAME", "DESCRIPTION", "PARAMETERS"]
