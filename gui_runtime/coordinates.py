"""坐标协议路由：按 manifest 声明的 coordinate_space 显式转换，不按组件名猜测。

拒绝非数值 / 非有限 / 越界预测，绝不 clamp 到边缘；裁剪或 padding 过的输入
先做偏移 / 缩放再比对原屏；命中矩形校验由契约给出。
"""

from __future__ import annotations

import math
from typing import Any

from .contracts import Contracts


class CoordinateRejected(Exception):
    """坐标预测被拒绝（非数值、非有限、越界、无转换声明）。"""


def _number(v: Any) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise CoordinateRejected("非数值坐标")
    f = float(v)
    if not math.isfinite(f):
        raise CoordinateRejected("非有限坐标")
    return f


class CoordinateRouter:
    def __init__(self, contracts: Contracts) -> None:
        c = contracts.protocol.get("coordinate") or {}
        self._action_space = c.get("action_space")
        self._hit_test = c.get("hit_test")
        self._reject = set(c.get("reject") or [])
        self._on_reject = c.get("on_reject")
        self._transforms = set(c.get("transforms") or [])
        self._conversions = {(x["from"], x["to"]) for x in (c.get("allowed_conversions") or [])}

    @property
    def action_space(self) -> str:
        return self._action_space

    def can_route(self, src: str | None) -> bool:
        if src is None or src == self._action_space:
            return True
        return (src, self._action_space) in self._conversions

    def _to_action(self, x: float, y: float, src: str | None,
                   screen: tuple[int, int] | None) -> tuple[float, float]:
        if src is None or src == self._action_space:
            return x, y
        if (src, self._action_space) not in self._conversions:
            raise CoordinateRejected(f"缺少 {src} -> {self._action_space} 的显式转换声明")
        if src == "pixels":
            if not screen:
                raise CoordinateRejected("像素转换缺少原屏尺寸")
            return x * 1000.0 / screen[0], y * 1000.0 / screen[1]
        if src == "normalized_1":
            return x * 1000.0, y * 1000.0
        raise CoordinateRejected(f"未实现的显式转换: {src}")

    def _apply_transform(self, x: float, y: float, transform: dict | None) -> tuple[float, float]:
        """裁剪 / padding / 缩放先还原到原屏坐标系，再比对。"""
        if not transform:
            return x, y
        kind = str(transform.get("type") or "")
        if kind not in self._transforms:
            raise CoordinateRejected(f"未声明的变换: {kind}")
        if kind == "crop":
            x += _number(transform.get("offset_x", 0))
            y += _number(transform.get("offset_y", 0))
        elif kind == "padding":
            x -= _number(transform.get("pad_x", 0))
            y -= _number(transform.get("pad_y", 0))
        elif kind == "scale":
            sx, sy = _number(transform.get("scale_x", 1)), _number(transform.get("scale_y", 1))
            if sx == 0 or sy == 0:
                raise CoordinateRejected("缩放系数为零")
            x, y = x / sx, y / sy
        return x, y

    def convert(self, point: Any, *, manifest: dict, transform: dict | None = None,
                screen: tuple[int, int] | None = None) -> tuple[float, float]:
        """把 manifest 声明空间里的预测点转换到动作约定空间并校验。"""
        if not isinstance(point, (list, tuple, dict)):
            raise CoordinateRejected("坐标必须是数值对")
        if isinstance(point, dict):
            raw_x, raw_y = point.get("x"), point.get("y")
        else:
            if len(point) != 2:
                raise CoordinateRejected("坐标必须是二维")
            raw_x, raw_y = point[0], point[1]
        x, y = _number(raw_x), _number(raw_y)
        src = (manifest.get("constraints") or {}).get("coordinate_space")
        if not self.can_route(src):
            raise CoordinateRejected("坐标约定不可转换")
        x, y = self._apply_transform(x, y, transform)
        x, y = self._to_action(x, y, src, screen)
        if "out_of_bounds" in self._reject and (x < 0 or y < 0 or x > 1000 or y > 1000):
            # 绝不 clamp 到边缘，直接拒绝
            raise CoordinateRejected("越界预测")
        return x, y

    def hit(self, point: tuple[float, float], rect: dict | None) -> bool:
        if not rect:
            return False
        if self._hit_test != "rectangle_contains":
            raise CoordinateRejected("未声明的命中校验方式")
        try:
            x0, y0 = _number(rect.get("x0")), _number(rect.get("y0"))
            x1, y1 = _number(rect.get("x1")), _number(rect.get("y1"))
        except (AttributeError, TypeError) as exc:
            raise CoordinateRejected("命中矩形格式错误") from exc
        return x0 <= point[0] <= x1 and y0 <= point[1] <= y1
