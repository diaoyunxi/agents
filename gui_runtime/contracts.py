"""版本化契约的加载与 fail-fast 校验。

核心代码只读契约：槽位、能力、动作空间、坐标约定、权限策略、预算与轨迹格式
全部来自 spec/ 目录。manifest 缺字段、坐标约定冲突、槽位能力无法满足不变量时
直接拒绝启动；契约变更不需要改这里的代码。
"""

from __future__ import annotations

from pathlib import Path

import yaml

SPEC_FILES = ("slots.yaml", "protocol.yaml", "policy.yaml", "budgets.yaml", "alignment.yaml")

MANIFEST_FIELDS = (
    "slot", "loop", "adapter", "provides", "requires", "constraints",
    "weights_or_service", "status", "known_limitations", "eval_evidence",
)
CONSTRAINT_FIELDS = ("modalities", "languages", "coordinate_space", "frame_rate", "stream_support")
STATUSES = ("available", "degraded", "absent")


class ContractError(Exception):
    """契约不合法，运行时必须拒绝启动。"""


def _load_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ContractError(f"契约读取失败 {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise ContractError(f"契约必须是对象: {path.name}")
    return data


class Contracts:
    """加载并校验整套契约，解析槽位与适配器的装配入口。"""

    def __init__(self, spec_dir: str | Path | None = None) -> None:
        self.spec_dir = Path(spec_dir) if spec_dir else Path(__file__).resolve().parent.parent / "spec"
        self.data: dict[str, dict] = {}
        self.manifests: list[dict] = []

    def load(self) -> Contracts:
        for name in SPEC_FILES:
            self.data[name] = _load_yaml(self.spec_dir / name)
        cap_dir = self.spec_dir / "capabilities"
        for path in sorted(cap_dir.glob("*.yaml")):
            self.manifests.append(_load_yaml(path))
        self.validate()
        return self

    # ---- 便捷访问 ----
    def __getitem__(self, name: str) -> dict:
        return self.data[name]

    @property
    def slots(self) -> list[dict]:
        return self["slots.yaml"].get("slots") or []

    @property
    def protocol(self) -> dict:
        return self["protocol.yaml"]

    @property
    def policy(self) -> dict:
        return self["policy.yaml"]

    @property
    def budgets(self) -> dict:
        return self["budgets.yaml"]

    @property
    def alignment(self) -> dict:
        return self["alignment.yaml"]

    def slot(self, name: str) -> dict:
        for s in self.slots:
            if s.get("slot") == name:
                return s
        raise ContractError(f"槽位未注册: {name}")

    def manifest_for(self, slot: str, adapter: str | None = None) -> dict:
        found = [m for m in self.manifests if m.get("slot") == slot]
        if adapter:
            found = [m for m in found if m.get("adapter") == adapter]
        if not found:
            raise ContractError(f"槽位缺少 manifest: {slot}")
        return found[0]

    def known_limitations(self) -> list[tuple[str, list[str]]]:
        return [(m.get("slot", ""), list(m.get("known_limitations") or [])) for m in self.manifests]

    def service_slots(self) -> list[dict]:
        """可由运行时配置注入服务地址的槽；槽名来自契约，不写死在核心代码。"""

        return [{"slot": s["slot"], "loop": s.get("loop"), "adapter": s["service_adapter"],
                 "requires_continuous_stream": bool(s.get("requires_continuous_stream"))}
                for s in self.slots if s.get("service_adapter")]

    # ---- 校验 ----
    def validate(self) -> None:
        versions = {self.data[n].get("schema_version") for n in SPEC_FILES}
        if len(versions) != 1 or None in versions:
            raise ContractError("schema_version 冲突或缺失")
        self._validate_manifests()
        self._validate_coordinates()
        self._validate_actions()
        self._validate_capability_coverage()
        self._validate_stream_support()

    def _validate_manifests(self) -> None:
        by_slot: dict[str, list[dict]] = {}
        for m in self.manifests:
            for field in MANIFEST_FIELDS:
                if field not in m:
                    raise ContractError(f"manifest 缺字段 {field}: {m.get('slot', '?')}")
            c = m.get("constraints")
            if not isinstance(c, dict):
                raise ContractError(f"constraints 必须是对象: {m['slot']}")
            for field in CONSTRAINT_FIELDS:
                if field not in c:
                    raise ContractError(f"constraints 缺字段 {field}: {m['slot']}")
            if m.get("status") not in STATUSES:
                raise ContractError(f"status 非法: {m['slot']}")
            if m.get("loop") not in ("fast", "slow", "offline"):
                raise ContractError(f"loop 非法: {m['slot']}")
            by_slot.setdefault(m["slot"], []).append(m)
        registered = {s.get("slot") for s in self.slots}
        for slot in registered:
            if slot not in by_slot:
                raise ContractError(f"槽位无 manifest: {slot}")
        for slot in by_slot:
            if slot not in registered:
                raise ContractError(f"manifest 指向未注册槽位: {slot}")

    def _allowed_spaces(self) -> set[str]:
        spaces = {self.protocol["coordinate"]["action_space"]}
        for conv in self.protocol["coordinate"].get("allowed_conversions") or []:
            spaces.add(conv["from"])
            spaces.add(conv["to"])
        return spaces

    def _validate_coordinates(self) -> None:
        allowed = self._allowed_spaces()
        for m in self.manifests:
            space = m["constraints"].get("coordinate_space")
            if space is None:
                continue
            if space not in allowed:
                raise ContractError(f"坐标约定冲突：{m['slot']} 声明 {space} 不可转换到动作约定")
        # 动作约定必须能接收每个 manifest 声明的空间
        action_space = self.protocol["coordinate"]["action_space"]
        conversions = self.protocol["coordinate"].get("allowed_conversions") or []
        for m in self.manifests:
            space = m["constraints"].get("coordinate_space")
            if space is None or space == action_space:
                continue
            if not any(c["from"] == space and c["to"] == action_space for c in conversions):
                raise ContractError(f"缺少 {space} -> {action_space} 的显式转换声明: {m['slot']}")

    def _validate_actions(self) -> None:
        a = self.protocol.get("action_space") or {}
        self_phases = set(a.get("phases") or [])
        if not {"begin", "delta", "ready"}.issubset(self_phases):
            raise ContractError("动作空间必须包含 begin / delta / ready")
        if not a.get("require_ts_ref"):
            raise ContractError("动作块必须要求 ts_ref")
        if self.protocol.get("timing", {}).get("expired_command") != "drop":
            raise ContractError("过期命令必须丢弃")
        if not self.protocol.get("branch_conditions", {}).get("independent_evidence_required"):
            raise ContractError("分支条件独立证据核对不可关闭")
        fields = self.protocol.get("blackboard", {}).get("fields") or []
        if not any(f.get("screen_derived") for f in fields):
            raise ContractError("契约必须显式声明哪些字段属于屏幕派生")
        if not all(k in self.protocol.get("final_states", {}) for k in ("verified", "unverified", "terminal")):
            raise ContractError("最终状态集合必须区分 verified / 未验证 / 终止类")

    def _validate_capability_coverage(self) -> None:
        provides: set[str] = set()
        for s in self.slots:
            provides.update(s.get("provides") or [])
        provides.add("trajectory_log")  # 非模型三件之一，由运行时写
        for s in self.slots:
            for need in s.get("requires") or []:
                if need not in provides:
                    raise ContractError(f"槽位能力无法满足不变量：{s.get('slot')} 需要 {need}")
            if s.get("loop") not in ("fast", "slow", "offline"):
                raise ContractError(f"回路归属非法: {s.get('slot')}")
        # 快回路预算不得包含慢/离线槽
        fast = self.budgets["loops"]["fast"]
        fast_slots = set(fast.get("includes_slots") or [])
        for s in self.slots:
            if s["loop"] in (fast.get("excludes_loops") or []) and s["slot"] in fast_slots:
                raise ContractError("慢回路组件计入了快回路预算")

    def _validate_stream_support(self) -> None:
        for s in self.slots:
            if not s.get("requires_continuous_stream"):
                continue
            adapter = s.get("real_adapter") or s.get("adapter")
            try:
                m = self.manifest_for(s["slot"], adapter)
            except ContractError:
                continue
            if not m["constraints"].get("stream_support"):
                # 默认装配入口可以是空实现；真机 profile 的入口必须支持连续流。
                # 这条由装配期按 profile 再校验一次。
                continue

    def resolve(self, profile: str = "mock") -> list[dict]:
        """按 profile 解析每个槽的适配器入口与 manifest。"""
        out = []
        for s in self.slots:
            adapter = s.get("real_adapter") if profile == "real" and s.get("real_adapter") else s.get("adapter")
            m = self.manifest_for(s["slot"], adapter)
            if s.get("requires_continuous_stream") and not m["constraints"].get("stream_support"):
                if profile == "real":
                    raise ContractError(f"stream_support 不足的组件不得装配到连续流槽: {s['slot']}")
                m = dict(m, status="degraded")
            out.append({"slot": s["slot"], "loop": s["loop"], "adapter": adapter,
                        "manifest": m, "status": s.get("status", "available"),
                        "service_adapter": s.get("service_adapter"),
                        "async_bypass": bool(s.get("async_bypass"))})
        return out
