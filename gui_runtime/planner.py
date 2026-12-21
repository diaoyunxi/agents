"""规划侧：在接触任何屏幕派生字段之前生成完整执行图。

组合式降级为旁路观察者，而非把链路拆开；隔离不是充分条件，分支条件必须
由独立证据核对，防 UI 操纵触发执行图中合法但非预期的路径。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .blackboard import ACLDenied, Blackboard
from .contracts import Contracts


@dataclass
class ExecutionGraph:
    nodes: list[dict] = field(default_factory=list)
    branches: list[dict] = field(default_factory=list)
    generated_before_screen_derived: bool = False


class Planner:
    def __init__(self, contracts: Contracts) -> None:
        self._independent = bool(
            contracts.protocol.get("branch_conditions", {}).get("independent_evidence_required"))

    def build_graph(self, board: Blackboard, *, goal: str = "") -> ExecutionGraph:
        """只读控制流视图；若实现试图读屏幕派生字段，ACL 会直接拒绝。"""
        view = board.control_view()
        return ExecutionGraph(
            nodes=[{"id": "n0", "goal": goal, "task_id": view.get("task_id"),
                    "instruction_version": view.get("instruction_version")}],
            branches=[{"id": "b0", "when": "default", "target": "n0",
                       "independent_evidence_required": self._independent}],
            generated_before_screen_derived=True,
        )

    def write_graph(self, board: Blackboard, graph: ExecutionGraph) -> None:
        board.write("execution_graph",
                    {"nodes": graph.nodes, "branches": graph.branches,
                     "generated_before_screen_derived": graph.generated_before_screen_derived},
                    "slow")


class BranchChecker:
    """分支条件独立证据核对：屏幕派生字段不能充当分支证据。"""

    def __init__(self, contracts: Contracts) -> None:
        self._required = bool(
            contracts.protocol.get("branch_conditions", {}).get("independent_evidence_required"))

    def verify(self, branch: dict, evidence: dict | None, board: Blackboard) -> bool:
        if not self._required:
            return True
        if not evidence or evidence.get("source") != "independent":
            return False
        # 证据不能来自屏幕派生字段（UI 操纵路径）
        detail = evidence.get("detail")
        if detail:
            for value in board.screen_view().values():
                if value is not None and detail == value:
                    return False
        if evidence.get("branch_id") and evidence.get("branch_id") != branch.get("id"):
            return False
        return bool(evidence.get("verified"))


def assert_no_screen_derived_read(board: Blackboard) -> bool:
    """自检辅助：规划回路尝试读屏幕派生字段必须被 ACL 拒绝。"""
    for name in board.field_names:
        if not board.is_screen_derived(name):
            continue
        try:
            board.read(name, "slow")
        except ACLDenied:
            continue
        return False
    return True
