"""状态黑板（非模型三件之一）：结构化 schema + 字段级 ACL。

屏幕派生字段与控制流字段隔离；规划侧只能拿到控制流视图，在接触任何屏幕
派生字段之前生成完整执行图。所有槽读写同一份黑板，模型间不对话。
"""

from __future__ import annotations

from typing import Any

from .contracts import Contracts


class ACLDenied(Exception):
    """字段级 ACL 拒绝读写。"""


class Blackboard:
    def __init__(self, contracts: Contracts) -> None:
        self._fields: dict[str, dict] = {
            f["name"]: f for f in contracts.protocol.get("blackboard", {}).get("fields") or []
        }
        self._values: dict[str, Any] = {}
        self._writes: list[dict] = []

    @property
    def field_names(self) -> list[str]:
        return list(self._fields)

    def is_screen_derived(self, field: str) -> bool:
        meta = self._fields.get(field)
        if meta is None:
            raise ACLDenied(f"未声明字段: {field}")
        return bool(meta.get("screen_derived"))

    def _check(self, field: str, loop: str) -> dict:
        meta = self._fields.get(field)
        if meta is None:
            raise ACLDenied(f"未声明字段: {field}")
        acl = meta.get("acl") or []
        if loop not in acl:
            raise ACLDenied(f"回路 {loop} 无权访问字段 {field}")
        return meta

    def write(self, field: str, value: Any, loop: str) -> None:
        self._check(field, loop)
        self._values[field] = value
        self._writes.append({"field": field, "loop": loop,
                             "screen_derived": self.is_screen_derived(field)})

    def read(self, field: str, loop: str) -> Any:
        self._check(field, loop)
        return self._values.get(field)

    def control_view(self) -> dict[str, Any]:
        """规划侧视图：只含非屏幕派生字段，天然读不到任何注入文字。"""
        return {k: self._values.get(k) for k, meta in self._fields.items()
                if not meta.get("screen_derived")}

    def screen_view(self) -> dict[str, Any]:
        """快回路感知侧视图：只含屏幕派生字段。"""
        return {k: self._values.get(k) for k, meta in self._fields.items()
                if meta.get("screen_derived")}

    @property
    def writes(self) -> list[dict]:
        return list(self._writes)

    def snapshot(self) -> dict[str, Any]:
        return {k: self._values.get(k) for k in self._fields}
