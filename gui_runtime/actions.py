"""动作块与客户端执行器协议。

动作分 begin / delta / ready：客户端收到 delta 即开始连续移动指针，
ready 才提交点击；Video/Audio 上行与 Action 下行全双工重叠。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .clock import Clock
from .contracts import Contracts


@dataclass
class ActionBlock:
    phase: str                    # begin | delta | ready
    type: str
    x: float = 0.0
    y: float = 0.0
    text: str = ""
    keys: str = ""
    ts: float = 0.0
    ts_ref: float | None = None
    task_id: str = ""
    instruction_version: str = ""
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"phase": self.phase, "type": self.type, "x": self.x, "y": self.y,
                "text": self.text, "keys": self.keys, "ts": self.ts,
                "ts_ref": self.ts_ref, "task_id": self.task_id,
                "instruction_version": self.instruction_version, **self.extra}


class ActionFactory:
    def __init__(self, contracts: Contracts, clock: Clock) -> None:
        self._phases = set((contracts.protocol.get("action_space") or {}).get("phases") or [])
        self._types = set((contracts.protocol.get("action_space") or {}).get("types") or [])
        self._require_ts_ref = bool((contracts.protocol.get("action_space") or {}).get("require_ts_ref"))
        self._clock = clock

    def make(self, phase: str, kind: str, *, ts_ref: float | None = None, **kw) -> ActionBlock:
        if phase not in self._phases:
            raise ValueError(f"未声明的动作阶段: {phase}")
        if kind not in self._types:
            raise ValueError(f"未声明的动作类型: {kind}")
        if self._require_ts_ref and ts_ref is None:
            raise ValueError("动作块必须带 ts_ref")
        return ActionBlock(phase=phase, type=kind, ts=self._clock.now(), ts_ref=ts_ref,
                           x=kw.get("x", 0.0), y=kw.get("y", 0.0),
                           text=kw.get("text", ""), keys=kw.get("keys", ""),
                           task_id=kw.get("task_id", ""),
                           instruction_version=kw.get("instruction_version", ""))


class ClientExecutor:
    """客户端执行器（非模型三件之一）的本地协议实现。

    维护连续指针状态机：delta 只移动，ready 才提交；begin 开一轮。
    真实输入投递由适配器完成，这里只保证状态语义与可验证性。
    """

    def __init__(self, contracts: Contracts, clock: Clock, sink=None) -> None:
        self._contracts = contracts
        self._clock = clock
        self._sink = sink
        self._pointer: tuple[float, float] | None = None
        self._phase = "idle"
        self._moves = 0
        self._commits = 0
        self._log: list[dict] = []

    @property
    def log(self) -> list[dict]:
        return list(self._log)

    @property
    def stats(self) -> dict:
        return {"moves": self._moves, "commits": self._commits,
                "pointer": self._pointer, "phase": self._phase}

    def accept(self, block: ActionBlock) -> dict:
        if self._clock.expired(block.ts_ref):
            return {"ok": False, "dropped": True, "reason": "ts_ref 过期"}
        if block.phase == "begin":
            self._phase = "moving"
            self._pointer = (block.x, block.y)
        elif block.phase == "delta":
            if self._phase != "moving":
                return {"ok": False, "reason": "delta 之前必须有 begin"}
            self._pointer = (block.x, block.y)
            self._moves += 1
        elif block.phase == "ready":
            if self._phase != "moving":
                return {"ok": False, "reason": "ready 之前必须有 begin/delta"}
            self._commits += 1
            self._phase = "idle"
        report = {"ok": True, "phase": block.phase, "type": block.type,
                  "pointer": self._pointer, "dropped": False}
        self._log.append(report)
        if self._sink:
            self._sink(block, report)
        return report
