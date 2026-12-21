"""适配器接口与注册表。

接入一个新组件 = 写一个适配器 + 一份 manifest + 通过 conformance 测试；
核心代码只按契约里的适配器入口加载，不出现任何实现名。
"""

from __future__ import annotations

import importlib
from typing import Any


class Adapter:
    """所有槽的统一接口；空实现 / mock / 真机实现都遵守它。"""

    def __init__(self, slot: str, manifest: dict, status: str = "available",
                 context: Any = None) -> None:
        self.slot = slot
        self.manifest = manifest
        self.status = status
        self.context = context
        self.degraded_marks: list[str] = []
        if status != "available":
            self.degraded_marks.append(f"{slot}:{status}")

    def observe(self, payload: dict) -> dict | None:
        """上行流入口（屏幕帧 / 音频分片 / 结构化界面信息）。"""
        return None

    def produce(self, payload: dict) -> dict | None:
        """回路内处理入口。"""
        return None

    def report(self) -> dict:
        return {"slot": self.slot, "status": self.status,
                "degraded_marks": list(self.degraded_marks)}


def load_adapter(entry: str, slot: str, manifest: dict, status: str = "available",
                 context: Any = None) -> Adapter:
    """按 manifest / slots.yaml 声明的入口字符串装配适配器。"""
    if ":" not in entry:
        raise ValueError(f"适配器入口格式错误: {entry}")
    mod_name, cls_name = entry.split(":", 1)
    mod = importlib.import_module(mod_name)
    cls = getattr(mod, cls_name)
    obj = cls(slot, manifest, status, context)
    if not isinstance(obj, Adapter):
        raise ValueError(f"适配器未实现统一接口: {entry}")
    return obj
