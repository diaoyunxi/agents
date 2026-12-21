"""统一时钟：帧 ts、音频 ts、动作 ts 共用一个单调时钟。

回传命令带 ts_ref，过期直接丢弃；有效期由 budgets.yaml 给定，核心不写阈值。
"""

from __future__ import annotations

import time

from .contracts import Contracts


class Clock:
    def __init__(self, contracts: Contracts) -> None:
        self._max_age = float(contracts.budgets.get("command_max_age_ms") or 0)
        self._origin = time.monotonic()

    def now(self) -> float:
        return (time.monotonic() - self._origin) * 1000.0

    def stamp(self, kind: str, **extra) -> dict:
        return {"kind": kind, "ts": self.now(), **extra}

    def expired(self, ts_ref: float | None, *, now: float | None = None) -> bool:
        if ts_ref is None:
            return True
        cur = self.now() if now is None else now
        try:
            age = cur - float(ts_ref)
        except (TypeError, ValueError):
            return True
        return age > self._max_age or age < -self._max_age

    @property
    def max_age_ms(self) -> float:
        return self._max_age
