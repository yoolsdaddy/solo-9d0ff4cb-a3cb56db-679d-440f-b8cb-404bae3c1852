"""父区委派交接核准：覆盖窗口、旧组提前停机、更正失效/恢复、持久化。

规则回顾（与题目逐条对应）：
* 只计清单中**负责该区**的实例；
* 从切换到旧委派缓存到期前（[switch, switch+TTL)），每个名字在旧组和新组
  都必须有尚未停机且当时有生效 A 版本的实例；
* 到期当秒（switch+TTL）只查新组；
* 有断档报最早时刻 / 域名 / 组别；全部通过才发核准号；
* 判定用最新清单与历史；按号查询反映完整快照，断档报失效，补齐恢复有效。
"""

from __future__ import annotations

import pytest

from app.handover import HandoverSpec, evaluate_handover
from app.main import create_app
from app.models import InstanceIn, VersionIn
from app.store import Store

ZONE = "example.test"
NAMES = ["www.example.test", "api.example.test"]
SWITCH = "2026-12-06T06:00:00Z"
TTL = 3600
EXPIRY = "2026-12-06T07:00:00Z"
WIN_FROM = "2026-12-06T00:00:00Z"
WIN_TO = "2026-12-08T00:00:00Z"

REQUEST = {
    "title": "example.test 委派切换",
    "zone": ZONE,
    "names": NAMES,
    "old_group": ["old-1", "old-2"],
    "new_group": ["new-1", "new-2"],
    "switch_at": SWITCH,
    "old_delegation_ttl": TTL,
    "shutdown_at": {"old-1": "2026-12-06T07:30:00Z", "new-2": "2026-12-06T07:30:00Z"},
}


# ---------------------------------------------------------------------------
# 夹具：构造一台带两个 A 版本的完整场景
# ---------------------------------------------------------------------------

def _seed_store(*, omit: tuple[str, ...] = (), zones: dict[str, list[str]] | None = None) -> Store:
    """构造 4 台区内实例（old-1/old-2/new-1/new-2），每台两个名字一个长窗口版本。

    ``omit`` 指定需要跳过的小版本（"instance::qname"），用于制造缺口。
    ``zones`` 可覆盖某些实例的责任区，用于验证“只计负责该区的实例”。
    """
    zones = zones or {}
    st = Store()
    insts = [InstanceIn(instance_id=iid, zones=zones.get(iid, [ZONE]))
             for iid in ("old-1", "old-2", "new-1", "new-2", "outsider")]
    if "outsider" not in zones:
        # 默认让 outsider 不负责该区
        insts[-1] = InstanceIn(instance_id="outsider", zones=["other.test"])
    st.upsert_instances(insts, mode="replace")
    versions = []
    for iid in ("old-1", "old-2", "new-1", "new-2"):
        for idx, qname in enumerate(NAMES):
            if f"{iid}::{qname}" in omit:
                continue
            versions.append(VersionIn(
                instance_id=iid, version_id=f"{iid}-v{idx}",
                qname=qname, qtype="A", value=f"198.18.{idx + 1}.{len(versions) % 90}",
                ttl=300, valid_from=WIN_FROM, valid_to=WIN_TO,
            ))
    st.add_versions(versions)
    return st


def _spec(**overrides) -> HandoverSpec:
    from app.normalization import epoch_seconds
    base = dict(
        zone=ZONE, names=NAMES, old_group=["old-1", "old-2", "outsider"],
        new_group=["new-1", "new-2"],
        switch_epoch=epoch_seconds(SWITCH), old_ttl=TTL,
        shutdown_epochs={"old-1": epoch_seconds("2026-12-06T07:30:00Z"),
                         "new-2": epoch_seconds("2026-12-06T07:30:00Z")},
    )
    base.update(overrides)
    return HandoverSpec(**base)


# ---------------------------------------------------------------------------
# 纯逻辑评估
# ---------------------------------------------------------------------------

def test_all_covered_is_valid_and_outsider_ignored():
    st = _seed_store()
    rs = st.current_report_set()
    result = evaluate_handover(_spec(), rs.instances, rs.records)
    assert result["valid"] is True and result["status"] == "valid"
    assert result["first_gap"] is None
    # outsider 在旧组清单里，但清单中不负责该区 → 被忽略
    assert result["ignored_instances"]["old"] == [
        {"instance_id": "outsider", "reason": "ZONE_NOT_IN_RESPONSIBILITY"}
    ]
    assert result["counted_instances"]["old"] == ["old-1", "old-2"]


def test_old_group_shutdown_before_expiry_breaks_handover():
    """旧组唯一可用实例在切换后、到期前停机 → 报最早断档（停机当秒）。"""
    st = _seed_store()
    rs = st.current_report_set()
    spec = _spec(shutdown_epochs={
        "old-1": __import__("app.normalization", fromlist=["epoch_seconds"]).epoch_seconds(
            "2026-12-06T06:30:00Z"),
        "old-2": __import__("app.normalization", fromlist=["epoch_seconds"]).epoch_seconds(
            "2026-12-06T06:30:00Z"),
    })
    result = evaluate_handover(spec, rs.instances, rs.records)
    assert result["valid"] is False and result["status"] == "invalid"
    gap = result["first_gap"]
    assert gap["at"] == "2026-12-06T06:30:00Z"      # 停机当秒即视为不可用
    assert gap["group"] == "old"
    assert gap["qname"] == "www.example.test"        # 名字按清单顺序最早报
    assert all(m["state"] == "SHUT_DOWN" for m in gap["member_states"])


def test_startup_window_uses_exclusive_expiry_and_checks_new_group_at_expiry():
    """旧组要求 [switch, expiry)；exactly expiry 那一秒只查新组。"""
    st = _seed_store()
    rs = st.current_report_set()
    from app.normalization import epoch_seconds
    # 旧组在 06:59:59 之后就不可用（07:00:00 停机）；新组在 07:00:00 可用
    spec = _spec(shutdown_epochs={
        "old-1": epoch_seconds(EXPIRY), "old-2": epoch_seconds(EXPIRY),
    })
    result = evaluate_handover(spec, rs.instances, rs.records)
    assert result["valid"] is True, result["first_gap"]
    assert result["checked_window"]["old"]["until_exclusive"] == EXPIRY
    assert result["checked_window"]["old"]["empty"] is False

    # 若把新组在到期当秒停机 → 到期当秒不再有新组，断档（只查新组）
    spec2 = _spec(shutdown_epochs={
        "old-1": epoch_seconds(EXPIRY), "old-2": epoch_seconds(EXPIRY),
        "new-1": epoch_seconds(EXPIRY), "new-2": epoch_seconds(EXPIRY),
    })
    r2 = evaluate_handover(spec2, rs.instances, rs.records)
    assert r2["valid"] is False
    assert r2["first_gap"]["at"] == EXPIRY and r2["first_gap"]["group"] == "new"


def test_zero_ttl_only_checks_new_group_at_switch():
    st = _seed_store()
    rs = st.current_report_set()
    from app.normalization import epoch_seconds
    spec = _spec(old_ttl=0, shutdown_epochs={"old-1": epoch_seconds(SWITCH), "old-2": epoch_seconds(SWITCH)})
    result = evaluate_handover(spec, rs.instances, rs.records)
    assert result["valid"] is True
    assert result["checked_window"]["old"]["empty"] is True


def test_missing_version_in_new_group_reports_new_group_gap():
    st = _seed_store(omit=("new-1::api.example.test", "new-2::api.example.test"))
    rs = st.current_report_set()
    result = evaluate_handover(_spec(), rs.instances, rs.records)
    assert result["valid"] is False
    gap = result["first_gap"]
    assert gap["group"] == "new" and gap["qname"] == "api.example.test"
    assert gap["at"] == SWITCH
    assert gap["reason"] == "NO_AVAILABLE_INSTANCE_WITH_EFFECTIVE_A"


def test_no_counted_instance_is_its_own_reason():
    st = _seed_store(zones={"old-1": ["other.test"], "old-2": ["other.test"]})
    rs = st.current_report_set()
    result = evaluate_handover(_spec(), rs.instances, rs.records)
    assert result["valid"] is False
    assert result["first_gap"]["group"] == "old"
    assert result["first_gap"]["reason"] == "NO_COUNTED_INSTANCE"


def test_effective_window_boundaries_are_half_open():
    """版本在 06:30:00 失效且无后继 → 断档从 06:30:00 开始（半开区间）。"""
    st = Store()
    st.upsert_instances([InstanceIn(instance_id="old-1", zones=[ZONE])], mode="replace")
    st.add_versions([VersionIn(
        instance_id="old-1", version_id="v", qname=NAMES[0], qtype="A",
        value="198.18.1.1", ttl=300,
        valid_from=WIN_FROM, valid_to="2026-12-06T06:30:00Z")])
    rs = st.current_report_set()
    spec = HandoverSpec(zone=ZONE, names=[NAMES[0]], old_group=["old-1"],
                        new_group=["old-1"], switch_epoch=__import__(
                            "app.normalization", fromlist=["epoch_seconds"]).epoch_seconds(SWITCH),
                        old_ttl=TTL, shutdown_epochs={})
    result = evaluate_handover(spec, rs.instances, rs.records)
    assert result["valid"] is False
    assert result["first_gap"]["at"] == "2026-12-06T06:30:00Z"


# ---------------------------------------------------------------------------
# HTTP：发号 / 断档不发号 / 更正后失效再补齐恢复 / 重启
# ---------------------------------------------------------------------------

def _load_demo(client):
    assert client.post("/api/v1/demo/handover-scenario").status_code == 200


def test_approval_issued_and_queryable(client):
    _load_demo(client)
    req = client.get("/api/v1/demo/handover-request").json()
    r = client.post("/api/v1/handover/approvals", json=req)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "valid" and body["valid"] is True
    approved = body["approval_id"]
    assert approved.startswith("ho-")
    listed = client.get("/api/v1/handover/approvals").json()["approvals"]
    assert any(a["approval_id"] == approved for a in listed)

    q = client.get(f"/api/v1/handover/approvals/{approved}")
    assert q.status_code == 200
    assert q.json()["status"] == "valid"
    assert q.json()["spec"]["switch_at"] == SWITCH
    assert q.json()["spec"]["old_delegation_ttl"] == TTL


def test_gap_denies_approval_with_earliest_position(client):
    _load_demo(client)
    req = client.get("/api/v1/demo/handover-request").json()
    # 为保住其它名字，用只有旧组提前停机的场景：两台旧组都在 06:31:00 停机
    req = dict(req, shutdown_at={"auth-old-01": "2026-12-06T06:31:00Z",
                                 "auth-old-02": "2026-12-06T06:31:00Z"})
    r = client.post("/api/v1/handover/approvals", json=req)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "HANDOVER_GAP"
    gap = err["details"]["first_gap"]
    assert gap["at"] == "2026-12-06T06:31:00Z"
    assert gap["group"] == "old"
    # 未发号：列表中无任何核准记录
    assert client.get("/api/v1/handover/approvals").json()["count"] == 0


def test_correction_invalidates_then_fix_restores(client):
    _load_demo(client)
    req = client.get("/api/v1/demo/handover-request").json()
    approved = client.post("/api/v1/handover/approvals", json=req).json()["approval_id"]
    assert client.get(f"/api/v1/handover/approvals/{approved}").json()["status"] == "valid"

    # 更正使新组 api 版本窗口从切换之后才开始 → 按号查询报失效与断档位置
    br = client.post("/api/v1/demo/handover-break")
    assert br.status_code == 200
    q = client.get(f"/api/v1/handover/approvals/{approved}").json()
    assert q["status"] == "invalid" and q["valid"] is False
    assert q["first_gap"]["at"] == SWITCH
    assert q["first_gap"]["qname"] == "api.example.test"
    assert q["first_gap"]["group"] == "new"
    assert q["registration"]["valid"] is True          # 登记当时有效
    assert q["queried_with"] == "current_inventory_and_history"

    # 补齐（再次更正窗口）→ 恢复有效，核准号不变
    fr = client.post("/api/v1/demo/handover-fix")
    assert fr.status_code == 200
    q2 = client.get(f"/api/v1/handover/approvals/{approved}").json()
    assert q2["status"] == "valid" and q2["first_gap"] is None
    assert q2["approval_id"] == approved
    assert q2["queried_with"] == "current_inventory_and_history"


def test_unknown_approval_404(client):
    r = client.get("/api/v1/handover/approvals/ho-does-not-exist")
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "HANDOVER_NOT_FOUND"


def test_registration_uses_latest_inventory_and_history(tmp_path):
    """登记前名单 / 历史有新提交，以新资料判定：缺版本时发不了号，补齐后可发。"""
    state = tmp_path / "state.json"
    st = Store(state_file=state)
    st.upsert_instances([InstanceIn(instance_id="old-1", zones=[ZONE]),
                         InstanceIn(instance_id="new-1", zones=[ZONE])], mode="replace")
    st.add_versions([
        VersionIn(instance_id="old-1", version_id="v", qname=NAMES[0], qtype="A",
                  value="198.18.1.1", ttl=300, valid_from=WIN_FROM, valid_to=WIN_TO),
        VersionIn(instance_id="new-1", version_id="v", qname=NAMES[0], qtype="A",
                  value="198.18.2.1", ttl=300, valid_from=WIN_FROM, valid_to=WIN_TO),
    ])
    app = create_app(store=st, seed_on_start=False)
    from fastapi.testclient import TestClient
    from app.normalization import epoch_seconds
    req = {"zone": ZONE, "names": NAMES, "old_group": ["old-1"], "new_group": ["new-1"],
           "switch_at": SWITCH, "old_delegation_ttl": TTL}
    with TestClient(app) as c:
        r = c.post("/api/v1/handover/approvals", json=req)
        # api.example.test 无人有版本 → 不发号
        assert r.status_code == 422 and r.json()["error"]["code"] == "HANDOVER_GAP"
        assert c.get("/api/v1/handover/approvals").json()["count"] == 0

        # 登记前补报 api 版本（两台都补），再次申请以最新资料判定 → 发号
        c.post("/api/v1/history", json={"versions": [
            {"instance_id": "old-1", "version_id": "v2", "qname": NAMES[1], "qtype": "A",
             "value": "198.18.1.2", "ttl": 300,
             "valid_from": WIN_FROM, "valid_to": WIN_TO},
            {"instance_id": "new-1", "version_id": "v2", "qname": NAMES[1], "qtype": "A",
             "value": "198.18.2.2", "ttl": 300,
             "valid_from": WIN_FROM, "valid_to": WIN_TO},
        ]})
        r2 = c.post("/api/v1/handover/approvals", json=req)
        assert r2.status_code == 200 and r2.json()["status"] == "valid"
        approved = r2.json()["approval_id"]
        assert approved.startswith("ho-")
    _ = epoch_seconds  # 保持导入用于可读性


def test_restart_keeps_approval_and_query_uses_latest_full_history(tmp_path):
    """重启后仍可按号查询；查询使用当前完整清单与历史，并保留登记快照审计。"""
    from fastapi.testclient import TestClient
    from app.seed import build_handover_demo
    state = tmp_path / "state.json"

    st = Store(state_file=state)
    bundle = build_handover_demo()
    st.upsert_instances(bundle["instances"], mode="replace")
    st.add_versions(bundle["versions"])
    req = bundle["request"]
    app = create_app(store=st, seed_on_start=False)
    with TestClient(app) as c:
        approved = c.post("/api/v1/handover/approvals", json=req).json()["approval_id"]
        assert c.get(f"/api/v1/handover/approvals/{approved}").json()["status"] == "valid"

    # 模拟容器重启：同一状态文件新建 Store
    st2 = Store(state_file=state)
    app2 = create_app(store=st2, seed_on_start=False)
    with TestClient(app2) as c2:
        q = c2.get(f"/api/v1/handover/approvals/{approved}")
        assert q.status_code == 200
        body = q.json()
        assert body["status"] == "valid"
        assert body["approval_id"] == approved
        assert body["spec"]["zone"] == ZONE
        assert body["queried_with"] == "current_inventory_and_history"
        # 登记时那次判定的完整清单 / 历史快照作审计留档持久化
        assert body["audit_snapshot"]["instance_count"] == 5
        assert body["audit_snapshot"]["history_version_count"] == 8
        payload = __import__("json").loads(state.read_text(encoding="utf-8"))
        assert approved in payload["handovers"]
        assert "snapshot" in payload["handovers"][approved]
        assert len(payload["handovers"][approved]["snapshot"]["records"]) == 8

        # 重启后发生更正使覆盖失效 → 按号查询同样报失效
        assert c2.post("/api/v1/demo/handover-break").status_code == 200
        body2 = c2.get(f"/api/v1/handover/approvals/{approved}").json()
        assert body2["status"] == "invalid"
        assert body2["first_gap"]["at"] == SWITCH
        # 补齐恢复
        assert c2.post("/api/v1/demo/handover-fix").status_code == 200
        assert c2.get(f"/api/v1/handover/approvals/{approved}").json()["status"] == "valid"


def test_request_validation_rejects_name_outside_zone(client):
    req = {
        "zone": ZONE, "names": ["outside.example.org"],
        "old_group": ["old-1"], "new_group": ["new-1"],
        "switch_at": SWITCH, "old_delegation_ttl": 60,
    }
    r = client.post("/api/v1/handover/approvals", json=req)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_continuous_gap_reported_once_per_name_and_group():
    """同段连续断档不重复报：两个实例同日停机只报一个起点。"""
    st = _seed_store()
    rs = st.current_report_set()
    from app.normalization import epoch_seconds
    spec = _spec(shutdown_epochs={
        "old-1": epoch_seconds("2026-12-06T06:30:00Z"),
        "old-2": epoch_seconds("2026-12-06T06:30:00Z"),
    })
    result = evaluate_handover(spec, rs.instances, rs.records)
    old_gaps = [g for g in result["gaps"] if g["group"] == "old"]
    assert result["valid"] is False
    assert result["gap_count"] == len(result["gaps"])
    # 两个名字各一个断档起点；同一段连续断档不因多个边界重复
    assert len(old_gaps) == 2
    assert [g["at"] for g in old_gaps] == ["2026-12-06T06:30:00Z"] * 2
    assert {g["qname"] for g in old_gaps} == set(NAMES)


def test_enough_old_instances_survive_early_shutdown_of_one():
    """旧组两台，其中一台提前停机的时刻仍由另一台覆盖 → 不断档。"""
    st = _seed_store()
    rs = st.current_report_set()
    from app.normalization import epoch_seconds
    spec = _spec(shutdown_epochs={"old-1": epoch_seconds("2026-12-06T06:30:00Z")})
    result = evaluate_handover(spec, rs.instances, rs.records)
    assert result["valid"] is True, result["first_gap"]


def test_openapi_lists_handover_paths(client):
    spec = client.get("/openapi.json").json()
    for p in ["/api/v1/handover/approvals", "/api/v1/handover/approvals/{approval_id}",
              "/api/v1/demo/handover-scenario"]:
        assert p in spec["paths"], p
