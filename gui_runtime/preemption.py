"""抢占双通道：声学抢占（快、误触多）与语义抢占（准、慢）并存。

触发时四件事必须同时做——取消在途生成、关掉动作/TTS 流、清空播放与动作队列、
把被截断轮次从历史裁掉。用户永远优先。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .clock import Clock


@dataclass
class PreemptionEvent:
    channel: str                  # acoustic | semantic
    ts: float
    generation_cancelled: bool
    streams_closed: bool
    queues_cleared: bool
    history_truncated: bool

    @property
    def all_four(self) -> bool:
        return all((self.generation_cancelled, self.streams_closed,
                    self.queues_cleared, self.history_truncated))


class Preemption:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._events: list[PreemptionEvent] = []
        self._generation_inflight = False
        self._streams_open = False
        self._playback: list[Any] = []
        self._actions: list[Any] = []
        self._history: list[Any] = []

    # ---- 客户端状态入口 ----
    def open_streams(self) -> None:
        self._streams_open = True
        self._generation_inflight = True

    def enqueue_playback(self, item: Any) -> None:
        self._playback.append(item)

    def enqueue_action(self, item: Any) -> None:
        self._actions.append(item)

    def append_history(self, item: Any) -> None:
        self._history.append(item)

    @property
    def playback(self) -> list[Any]:
        return list(self._playback)

    @property
    def actions(self) -> list[Any]:
        return list(self._actions)

    @property
    def history(self) -> list[Any]:
        return list(self._history)

    @property
    def streams_open(self) -> bool:
        return self._streams_open

    def trigger(self, channel: str) -> PreemptionEvent:
        if channel not in ("acoustic", "semantic"):
            raise ValueError("抢占通道必须是 acoustic / semantic")
        # 四件事同时做，不做条件分支
        self._generation_inflight = False
        self._streams_open = False
        self._playback.clear()
        self._actions.clear()
        self._history.clear()
        ev = PreemptionEvent(channel=channel, ts=self._clock.now(),
                             generation_cancelled=not self._generation_inflight,
                             streams_closed=not self._streams_open,
                             queues_cleared=not self._playback and not self._actions,
                             history_truncated=not self._history)
        self._events.append(ev)
        return ev

    @property
    def events(self) -> list[PreemptionEvent]:
        return list(self._events)
