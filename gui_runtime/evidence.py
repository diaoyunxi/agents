"""证据校验拆成「同步提交前证据」与「异步轨迹审计」两个独立槽。

不可逆动作的证据不得晚于提交；每步实时反馈不得进入关键回路。
完成状态只认独立证据，不采信模型自报成功；最终状态集合由契约给定，
且必须区分 verified / 未验证 / 终止类。
"""

from __future__ import annotations

from dataclasses import dataclass

from .contracts import Contracts


@dataclass
class Evidence:
    source: str            # independent | self_report | none
    detail: str = ""
    ts_ref: float | None = None
    verified: bool = False


class SyncEvidence:
    """快回路内的提交前证据槽：只接受独立证据。"""

    def __init__(self, contracts: Contracts) -> None:
        self._need = bool(contracts.policy["gate"].get("irreversible_requires_precommit_evidence"))

    def collect(self, grounding: dict | None) -> Evidence | None:
        if not grounding:
            return None
        if not grounding.get("independent"):
            return None
        return Evidence(source="independent", detail=str(grounding.get("detail") or ""),
                        ts_ref=grounding.get("ts_ref"), verified=bool(grounding.get("verified")))

    @property
    def required_for_irreversible(self) -> bool:
        return self._need


class AsyncAudit:
    """离线/慢回路的异步轨迹审计槽，与同步槽相互独立。"""

    def __init__(self, contracts: Contracts) -> None:
        self._records: list[dict] = []
        self._fields = set((contracts.alignment.get("trajectory_log") or {}).get("fields") or [])

    def audit(self, trajectory: dict) -> dict:
        missing = sorted(self._fields - set(trajectory))
        out = {"complete": not missing, "missing_fields": missing,
               "independent": str(trajectory.get("final_result") or "") in ("verified_success",)}
        self._records.append(out)
        return out

    @property
    def records(self) -> list[dict]:
        return list(self._records)


class Completion:
    """完成状态只认独立证据；最终状态集合来自契约。"""

    def __init__(self, contracts: Contracts) -> None:
        self._states = contracts.protocol.get("final_states") or {}

    def classify(self, *, independent_evidence: Evidence | None,
                 self_report: str = "") -> str:
        # 模型自报成功一律不采信
        if independent_evidence and independent_evidence.verified \
                and independent_evidence.source == "independent":
            return (self._states.get("verified") or ["verified_success"])[0]
        _ = self_report
        return (self._states.get("unverified") or ["unverified"])[0]

    def is_terminal(self, state: str) -> bool:
        return state in (self._states.get("terminal") or [])

    def no_expected_change(self, streak: int, *, limit: int) -> bool:
        """连续 N 步无预期变化触发重规划或回退（limit 由契约调用方给出）。"""
        return streak >= limit
