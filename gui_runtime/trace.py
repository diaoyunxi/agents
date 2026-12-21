"""所有槽共享同一份轨迹日志（帧、动作、ts、闸判定、最终结果）离线回流。

字段集合来自 alignment.yaml；训练集与评测集严格隔离，隔离规则由契约声明。
不做训练、不定义训练入口与配方，只提供可回流的结构化日志。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .contracts import Contracts


class TrajectoryLog:
    def __init__(self, contracts: Contracts, base_dir: Path | None = None) -> None:
        spec = contracts.alignment.get("trajectory_log") or {}
        self._fields = list(spec.get("fields") or [])
        self._path = (base_dir or Path.cwd()) / str(spec.get("path") or ".gui_runtime/trajectories")
        self._format = str(spec.get("format") or "jsonl")
        self._records: list[dict] = []
        self._train_ids: set[str] = set()
        self._eval_ids: set[str] = set()
        self._isolated = bool((contracts.alignment.get("isolation") or {}).get("train_eval") == "strict")

    def append(self, **entry: Any) -> dict:
        rec = {k: entry.get(k) for k in self._fields}
        self._records.append(rec)
        return rec

    @property
    def records(self) -> list[dict]:
        return list(self._records)

    def mark_train(self, task_id: str) -> None:
        self._train_ids.add(str(task_id))

    def mark_eval(self, task_id: str) -> None:
        self._eval_ids.add(str(task_id))

    def isolation_ok(self) -> bool:
        if not self._isolated:
            return True
        return not (self._train_ids & self._eval_ids)

    def flush(self) -> Path:
        self._path.mkdir(parents=True, exist_ok=True)
        out = self._path / ("trajectory." + self._format)
        with out.open("a", encoding="utf-8") as fh:
            for rec in self._records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return out
