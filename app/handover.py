"""DNS 父区委派交接核准（纯逻辑，不依赖 FastAPI / 存储）。

场景
----
父区把某个 zone 的 DNS 委派从**旧权威组**切到**新权威组**后，已经缓存了
旧委派记录的递归解析器仍可能继续向旧权威发起查询，最长持续到
``旧委派 TTL`` 到期。交接期间必须保证区内每个关键 A 记录名：

* 在 ``[切换时刻, 切换时刻 + 旧委派 TTL)`` 内，**旧组和新组**都至少有一台
  **尚未停机**且**当时有生效 A 版本**的实例（只计清单中负责该区的实例）；
* 在 ``切换时刻 + 旧委派 TTL`` **这一秒**，只要求**新组**覆盖（旧委派缓存
  到期当秒，缓存项已失效，不再可能命中旧权威）。

若存在任一断档（某个时刻 / 名字 / 组别没有任何可用实例），核准不通过，
并报出**最早**的断档时刻、域名与组别。

本模块只做评估，不落库；评估结果完全由调用方传入的
``instances``（当前权威实例清单）与 ``records``（当前历史版本）决定，
因此同一份核准条件可以用**最新资料**反复复核（“后来补齐则恢复有效”）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

from .normalization import covers_zone, iso_z

GROUP_LABELS = {"old": "旧权威组", "new": "新权威组"}
GROUP_ORDER = {"old": 0, "new": 1}


@dataclass
class HandoverSpec:
    """一次交接核准的条件（不含清单 / 历史快照）。"""

    zone: str
    names: list[str]
    old_group: list[str]
    new_group: list[str]
    switch_epoch: int
    old_ttl: int
    # instance_id -> 拟停机 epoch；None / 缺省表示不计划停机。
    shutdown_epochs: dict[str, Optional[int]] = field(default_factory=dict)

    @property
    def expiry_epoch(self) -> int:
        return self.switch_epoch + int(self.old_ttl)


# ---------------------------------------------------------------------------
# 清单过滤：只计“清单中负责该区”的实例
# ---------------------------------------------------------------------------


def _membership_reason(instance_id: str, instances: dict[str, dict[str, Any]],
                       zone: str) -> Optional[str]:
    """返回 None 表示该实例计入；否则返回未计入原因。"""
    inst = instances.get(instance_id)
    if inst is None:
        return "NOT_IN_INVENTORY"
    zones = inst.get("zones") or []
    if not any(covers_zone(zone, z) for z in zones):
        return "ZONE_NOT_IN_RESPONSIBILITY"
    return None


def _split_group(group: list[str], instances: dict[str, dict[str, Any]],
                 zone: str) -> tuple[list[str], list[dict[str, Any]]]:
    counted: list[str] = []
    ignored: list[dict[str, Any]] = []
    seen: set[str] = set()
    for iid in group:
        if iid in seen:
            continue
        seen.add(iid)
        reason = _membership_reason(iid, instances, zone)
        if reason is None:
            counted.append(iid)
        else:
            ignored.append({"instance_id": iid, "reason": reason})
    return counted, ignored


# ---------------------------------------------------------------------------
# 版本索引与覆盖判断
# ---------------------------------------------------------------------------


def _build_a_version_index(records: list[dict[str, Any]]) -> dict[tuple[str, str], list[tuple[int, Optional[int]]]]:
    """(instance_id, qname) -> [(valid_from_epoch, valid_to_epoch|None), ...] 仅 A 记录。"""
    index: dict[tuple[str, str], list[tuple[int, Optional[int]]]] = {}
    for rec in records:
        if str(rec.get("qtype", "")).upper() != "A":
            continue
        vf = int(rec["vf_epoch"])
        vt = rec.get("vt_epoch")
        key = (rec["instance_id"], rec["qname"])
        index.setdefault(key, []).append((vf, None if vt is None else int(vt)))
    return index


def _member_state(
    instance_id: str,
    name: str,
    at_epoch: int,
    spec: HandoverSpec,
    versions: dict[tuple[str, str], list[tuple[int, Optional[int]]]],
) -> str:
    """成员在某一秒的状态：OK / SHUT_DOWN / NO_EFFECTIVE_A_VERSION。

    * 停机按半开处理：``shutdown_at <= t`` 即视为已停机（停机当秒不再服务）；
    * 生效时段按 ``[valid_from, valid_to)``（与项目其他模块一致）。
    """
    sd = spec.shutdown_epochs.get(instance_id)
    if sd is not None and at_epoch >= int(sd):
        return "SHUT_DOWN"
    for vf, vt in versions.get((instance_id, name), []):
        if vf <= at_epoch and (vt is None or at_epoch < vt):
            return "OK"
    return "NO_EFFECTIVE_A_VERSION"


def _coverage(
    group: list[str],
    name: str,
    at_epoch: int,
    spec: HandoverSpec,
    versions: dict[tuple[str, str], list[tuple[int, Optional[int]]]],
) -> tuple[bool, list[dict[str, Any]]]:
    """返回 (是否有可用实例, 每个计入实例的状态明细)。"""
    states: list[dict[str, Any]] = []
    covered = False
    for iid in group:
        state = _member_state(iid, name, at_epoch, spec, versions)
        states.append({"instance_id": iid, "state": state})
        if state == "OK":
            covered = True
    return covered, states


# ---------------------------------------------------------------------------
# 候选断档时刻
# ---------------------------------------------------------------------------


def _candidate_instants(
    spec: HandoverSpec,
    versions: dict[tuple[str, str], list[tuple[int, Optional[int]]]],
    relevant_instances: set[str],
) -> set[int]:
    """收集覆盖状态可能发生变化的整秒。

    覆盖状态只在以下边界改变：窗口起点、版本有效期起止、实例停机时刻、
    新组检查窗口终点。逐秒扫描在 TTL 很大时不可行，故只检查这些边界：
    若某处没有覆盖，最早断档必然出现在起点或某个“覆盖消失”的边界上。
    """
    start = spec.switch_epoch
    expiry = spec.expiry_epoch
    events: set[int] = {start, expiry}
    for name in spec.names:
        for iid in relevant_instances:
            sd = spec.shutdown_epochs.get(iid)
            if sd is not None and start < int(sd) <= expiry:
                events.add(int(sd))
            for vf, vt in versions.get((iid, name), []):
                if start < vf <= expiry:
                    events.add(vf)          # 覆盖可能在此刻恢复
                if vt is not None and start < vt <= expiry:
                    events.add(vt)          # 覆盖可能在此刻消失
    return events


# ---------------------------------------------------------------------------
# 主评估入口
# ---------------------------------------------------------------------------


def evaluate_handover(
    spec: HandoverSpec,
    instances: dict[str, dict[str, Any]],
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """用给定的完整清单 / 历史评估一次交接，返回可直接 JSON 序列化的结果。"""
    start = spec.switch_epoch
    expiry = spec.expiry_epoch

    old_counted, old_ignored = _split_group(spec.old_group, instances, spec.zone)
    new_counted, new_ignored = _split_group(spec.new_group, instances, spec.zone)

    versions = _build_a_version_index(records)
    relevant_instances = set(old_counted) | set(new_counted) | {
        iid for iid in spec.shutdown_epochs if iid in spec.old_group or iid in spec.new_group
    } | set(spec.old_group) | set(spec.new_group)

    events = sorted(_candidate_instants(spec, versions, relevant_instances))

    # 旧组检查 [start, expiry)；旧 TTL=0 时为空窗口。
    # 新组检查 [start, expiry]：到期当秒只查新组。
    windows = {
        "old": (start, expiry - 1),
        "new": (start, expiry),
    }
    names = spec.names

    gaps: list[dict[str, Any]] = []
    for group_name in ("old", "new"):
        lo, hi = windows[group_name]
        if lo > hi:
            continue
        group = {"old": old_counted, "new": new_counted}[group_name]
        # 每个名字记录上一秒是否被覆盖；只在“覆盖 → 断档”的边界报一次，
        # 同一段连续断档不重复报。窗口起点若已断档也算一次。
        prev_covered = {name: True for name in names}
        for at in events:
            if at < lo or at > hi:
                continue
            for name_index, name in enumerate(names):
                covered, member_states = _coverage(group, name, at, spec, versions)
                if not covered and prev_covered[name]:
                    reason = ("NO_COUNTED_INSTANCE" if not group
                              else "NO_AVAILABLE_INSTANCE_WITH_EFFECTIVE_A")
                    gaps.append({
                        "at": iso_z(at),
                        "at_epoch": at,
                        "qname": name,
                        "group": group_name,
                        "group_label": GROUP_LABELS[group_name],
                        "name_index": name_index,
                        "reason": reason,
                        "counted_instance_ids": list(group),
                        "member_states": member_states,
                        "message": (
                            f"{iso_z(at)} 起，{name} 在{GROUP_LABELS[group_name]}没有"
                            f"尚未停机且当时有生效 A 版本的实例（断档）。"
                        ),
                    })
                prev_covered[name] = covered

    gaps.sort(key=lambda g: (g["at_epoch"], GROUP_ORDER[g["group"]], g["name_index"]))
    first_gap = gaps[0] if gaps else None

    if first_gap is None:
        message = (
            f"交接核准通过：{spec.zone} 内 {len(names)} 个 A 记录名在 "
            f"{iso_z(start)}～{iso_z(expiry)}（旧组截至 {iso_z(expiry - 1)}）"
            f"均满足覆盖要求。"
        )
    else:
        message = (
            f"交接核准未通过：最早断档出现在 {first_gap['at']}，域名 "
            f"{first_gap['qname']}，{first_gap['group_label']}无可用实例。"
        )

    return {
        "valid": first_gap is None,
        "status": "valid" if first_gap is None else "invalid",
        "message": message,
        "zone": spec.zone,
        "names": list(names),
        "old_group": list(spec.old_group),
        "new_group": list(spec.new_group),
        "switch_at": iso_z(start),
        "old_delegation_ttl": int(spec.old_ttl),
        "expiry_at": iso_z(expiry),
        "shutdown_at": {
            iid: (iso_z(sd) if sd is not None else None)
            for iid, sd in sorted(spec.shutdown_epochs.items())
        },
        "checked_window": {
            "old": {
                "from": iso_z(start),
                "until_exclusive": iso_z(expiry),
                "empty": start == expiry,
            },
            "new": {
                "from": iso_z(start),
                "until_inclusive": iso_z(expiry),
                "empty": False,
            },
        },
        "counted_instances": {"old": old_counted, "new": new_counted},
        "ignored_instances": {"old": old_ignored, "new": new_ignored},
        "gaps": gaps,
        "first_gap": first_gap,
        "gap_count": len(gaps),
    }


def evaluate_handover_basis(
    spec: HandoverSpec,
    instances: dict[str, dict[str, Any]],
    records: list[dict[str, Any]],
    *,
    report_set_id: Optional[str] = None,
) -> dict[str, Any]:
    """评估并补充“本次判定所用完整清单 / 历史”的基准信息。"""
    result = evaluate_handover(spec, instances, records)
    result["basis"] = {
        "report_set_id": report_set_id,
        "instance_count": len(instances),
        "history_version_count": len(records),
        "latest_record_updated_at": max(
            (str(r.get("updated_at")) for r in records), default=None
        ),
        "rule": "只计清单中负责该区的实例；停机时刻半开；生效时段 [from, to)。",
    }
    return result


def spec_to_canonical(spec: HandoverSpec, note: Optional[str] = None) -> dict[str, Any]:
    """把规格转为可持久化 / 可回显的 JSON 字典。"""
    return {
        "zone": spec.zone,
        "names": list(spec.names),
        "old_group": list(spec.old_group),
        "new_group": list(spec.new_group),
        "switch_at": iso_z(spec.switch_epoch),
        "switch_epoch": int(spec.switch_epoch),
        "old_delegation_ttl": int(spec.old_ttl),
        "expiry_at": iso_z(spec.expiry_epoch),
        "shutdown": {
            iid: (iso_z(sd) if sd is not None else None)
            for iid, sd in sorted(spec.shutdown_epochs.items())
        },
        "shutdown_epochs": {
            iid: (int(sd) if sd is not None else None)
            for iid, sd in sorted(spec.shutdown_epochs.items())
        },
        "note": note,
    }


def spec_from_canonical(data: dict[str, Any]) -> HandoverSpec:
    """从持久化字典还原规格（优先使用整秒 epoch 字段）。"""
    def _epoch(value: str) -> int:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())

    shutdown_epochs = data.get("shutdown_epochs")
    if shutdown_epochs is None:
        shutdown_epochs = {
            iid: (None if value is None else _epoch(value))
            for iid, value in (data.get("shutdown") or {}).items()
        }
    switch_epoch = data.get("switch_epoch")
    if switch_epoch is None:
        switch_epoch = _epoch(data["switch_at"])
    shutdown_epochs = {
        k: (None if v is None else int(v)) for k, v in shutdown_epochs.items()
    }
    return HandoverSpec(
        zone=data["zone"],
        names=list(data.get("names") or []),
        old_group=list(data.get("old_group") or []),
        new_group=list(data.get("new_group") or []),
        switch_epoch=int(switch_epoch),
        old_ttl=int(data["old_delegation_ttl"]),
        shutdown_epochs=shutdown_epochs,
    )
