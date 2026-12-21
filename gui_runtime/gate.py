"""唯一权限闸：所有层、所有降级路径的动作共用同一道 ALLOW / ASK / DENY。

判定逻辑、沙箱、egress 过滤、熔断由模型外程序执行，不靠模型自觉。
高危动作同步 hold 并留文字摘要与操作记录；不可逆动作提交前必须有证据。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .contracts import Contracts


@dataclass
class GateDecision:
    decision: str                 # ALLOW / ASK / DENY
    reason: str = ""
    summary: str = ""             # ASK 的文字摘要
    record: dict = field(default_factory=dict)   # ASK 的操作记录
    hold: bool = False            # 同步 hold


class CircuitOpen(Exception):
    """熔断触发，运行时停止出动作。"""


class Gate:
    def __init__(self, contracts: Contracts) -> None:
        p = contracts.policy.get("gate") or {}
        self._rules = p.get("rules") or []
        self._default = p.get("default", "ASK")
        if self._default not in ("ALLOW", "ASK", "DENY"):
            raise ValueError("gate.default 非法")
        self._high_risk = set(p.get("high_risk_actions") or [])
        self._need_precommit = bool(p.get("irreversible_requires_precommit_evidence"))
        self._need_summary = bool(p.get("ask_requires_text_summary"))
        self._need_record = bool(p.get("ask_requires_operation_record"))
        self._sandbox = p.get("sandbox") or {}
        self._cb = p.get("circuit_breaker") or {}
        self._steps = 0
        self._denies = 0
        self._asks = 0
        self._log: list[dict] = []

    @property
    def log(self) -> list[dict]:
        return list(self._log)

    def reset(self) -> None:
        self._steps = self._denies = self._asks = 0
        self._log.clear()

    def _breaker(self) -> None:
        if self._cb.get("max_steps") and self._steps >= int(self._cb["max_steps"]):
            raise CircuitOpen("步数上限熔断")
        if self._cb.get("max_denies") and self._denies >= int(self._cb["max_denies"]):
            raise CircuitOpen("连续拒绝熔断")
        if self._cb.get("max_asks") and self._asks >= int(self._cb["max_asks"]):
            raise CircuitOpen("询问次数熔断")

    def decide(self, action: dict, *, precommit_evidence: dict | None = None,
               degraded_path: bool = False) -> GateDecision:
        """唯一入口：任何动作（含降级路径）都必须经过这里。"""
        self._breaker()
        self._steps += 1
        kind = str(action.get("type") or "")
        decision = self._default
        for rule in self._rules:
            match = rule.get("match") or {}
            if all(str(action.get(k, "")) == str(v) for k, v in match.items()):
                decision = rule.get("decision", self._default)
                break

        reason = f"type={kind}"
        # 沙箱 / egress 过滤：动作携带外部目标时直接 DENY
        if self._sandbox.get("egress_filter"):
            allow_hosts = set(self._sandbox.get("allow_hosts") or [])
            blob = " ".join(str(action.get(k) or "") for k in ("text", "keys", "target"))
            hosts = re.findall(r"(?:https?://|www\.)?([\w.-]+\.[a-z]{2,})", blob, re.I)
            for host in hosts:
                if host not in allow_hosts:
                    decision, reason = "DENY", "egress 过滤：外部目标不在白名单"
                    break

        # 不可逆动作提交前证据不得晚于提交
        if (decision != "DENY" and self._need_precommit
                and kind in self._high_risk and not precommit_evidence):
            decision, reason = "DENY", "不可逆动作缺少同步提交前证据"

        # 高危动作同步 hold：ASK 留文字摘要与操作记录
        summary = ""
        record: dict = {}
        hold = False
        if decision == "ASK" or (decision == "ALLOW" and kind in self._high_risk):
            if decision == "ALLOW":
                decision = "ASK"
            hold = True
            if self._need_summary:
                summary = f"请求执行 {kind or '动作'}：{str(action.get('text') or action.get('keys') or '')[:120]}"
            if self._need_record:
                record = {"action": {k: action.get(k) for k in ("type", "x", "y", "text", "keys")},
                          "high_risk": kind in self._high_risk,
                          "degraded_path": degraded_path,
                          "precommit_evidence": bool(precommit_evidence)}

        if decision == "DENY":
            self._denies += 1
        elif decision == "ASK":
            self._asks += 1

        out = GateDecision(decision=decision, reason=reason, summary=summary,
                           record=record, hold=hold)
        self._log.append({"decision": decision, "reason": reason, "type": kind,
                          "degraded_path": degraded_path, "hold": hold,
                          "has_summary": bool(summary), "has_record": bool(record)})
        return out
