"""内置演示场景（确定性时间线，固定在 2026-12-06 UTC）。

场景：上海递归解析器 ``resolver-shanghai-01`` 上，客户端查询
``www.example.test`` 被解析到错误地址 ``203.0.113.66``。

时间线（所有 TTL 算术均可手算复核）::

    02:00:00  解析器从 auth-cname-01 取回 CNAME www→cdn.example.net（T0=600，E=02:10:00）
    02:02:00  解析器从 auth-a-02  取回 cdn A=203.0.113.66（错误版本，T0=300，E=02:07:00）
    02:07:00  错误 A 缓存到期，恰好刷新，从 auth-a-01 取回正确 A=203.0.113.10（E=02:12:00）

同批还包含：conflict.example.test 的抓包冲突、api.example.org 的漏报实例、
mismatch.example.net 对不上历史的记录。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import CaptureObservationIn, InstanceIn, VersionIn

DAY = datetime(2026, 12, 6, tzinfo=timezone.utc)


def T(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(2026, 12, 6, hour, minute, second, tzinfo=timezone.utc)


def D(end_day: int = 7) -> datetime:
    return datetime(2026, 12, end_day, 0, 0, 0, tzinfo=timezone.utc)


@dataclass
class SeedBundle:
    instances: list[InstanceIn]
    versions: list[VersionIn]
    captures: dict[str, tuple[str, list[CaptureObservationIn]]]
    incident: dict = field(default_factory=dict)
    resolver_id: str = "resolver-shanghai-01"


def build_seed() -> SeedBundle:
    instances = [
        InstanceIn(instance_id="auth-cname-01", name="权威-CNAME-主",
                   zones=["example.test"], role="primary",
                   endpoints=["10.10.0.11:53"], tags={"site": "shanghai"}),
        InstanceIn(instance_id="auth-cname-02", name="权威-CNAME-备",
                   zones=["example.test"], role="secondary",
                   endpoints=["10.10.0.12:53"], tags={"site": "beijing"}),
        InstanceIn(instance_id="auth-a-01", name="权威-A-北京",
                   zones=["cdn.example.net"], role="primary",
                   endpoints=["10.20.0.21:53"], tags={"site": "beijing"}),
        InstanceIn(instance_id="auth-a-02", name="权威-A-上海",
                   zones=["cdn.example.net"], role="authoritative",
                   endpoints=["10.20.0.22:53"], tags={"site": "shanghai"}),
        InstanceIn(instance_id="auth-ghost", name="权威-未报送历史",
                   zones=["example.org"], role="authoritative",
                   endpoints=["10.30.0.31:53"], tags={"site": "unknown"}),
        InstanceIn(instance_id="auth-mm", name="权威-对照",
                   zones=["mismatch.example.net"], role="authoritative",
                   endpoints=["10.40.0.41:53"]),
        InstanceIn(instance_id="auth-conflict", name="权威-冲突样例",
                   zones=["conflict.example.test"], role="authoritative",
                   endpoints=["10.50.0.51:53"]),
    ]

    versions = [
        # --- www.example.test 的 CNAME：主实例稳定指向 cdn.example.net，T0=600 ---
        VersionIn(instance_id="auth-cname-01", version_id="c-v1",
                  qname="www.example.test", qtype="CNAME", value="cdn.example.net",
                  ttl=600, valid_from=T(0, 0), valid_to=T(6, 0),
                  note="主用 CNAME，全天演练窗口内未变更"),
        # 备实例的版本值/TTL 不同，因此不可能解释本批 CNAME 抓包
        VersionIn(instance_id="auth-cname-02", version_id="c-backup-v1",
                  qname="www.example.test", qtype="CNAME", value="cdn-backup.example.net",
                  ttl=300, valid_from=T(0, 0), valid_to=D(7),
                  note="备用 CNAME 目标，与本次抓包值不符"),
        # --- cdn.example.net 的 A：北京实例始终是正确地址 ---
        VersionIn(instance_id="auth-a-01", version_id="a-good-v1",
                  qname="cdn.example.net", qtype="A", value="203.0.113.10",
                  ttl=300, valid_from=T(0, 0), valid_to=T(12, 0),
                  note="正确地址版本"),
        # --- 上海实例在 01:00-05:00 发出错误地址（事件根因版本）---
        VersionIn(instance_id="auth-a-02", version_id="a-bad-v1",
                  qname="cdn.example.net", qtype="A", value="203.0.113.66",
                  ttl=300, valid_from=T(1, 0), valid_to=T(5, 0),
                  note="演练中被误配置的错误地址版本"),
        # --- 对不上历史的记录：历史只有 .1，抓包却是 .9 ---
        VersionIn(instance_id="auth-mm", version_id="mm-v1",
                  qname="mismatch.example.net", qtype="A", value="198.51.100.1",
                  ttl=180, valid_from=T(0, 0), valid_to=T(12, 0),
                  note="该域名唯一报送版本"),
        # --- 冲突样例域名的历史 ---
        VersionIn(instance_id="auth-conflict", version_id="cf-v1",
                  qname="conflict.example.test", qtype="A", value="198.51.100.20",
                  ttl=120, valid_from=T(0, 0), valid_to=D(7),
                  note="冲突样例"),
    ]

    def obs(oid: str, ts: datetime, qname: str, qtype: str, value: str, rem: int) -> CaptureObservationIn:
        return CaptureObservationIn(observation_id=oid, ts=ts, qname=qname, qtype=qtype,
                                    value=value, ttl_remaining=rem)

    observations = [
        # CNAME 段：R=02:00:00, T0=600, E=02:10:00；四条观测 E 恒等
        obs("c-obs-1", T(2, 1, 0), "www.example.test", "CNAME", "cdn.example.net", 540),
        obs("c-obs-2", T(2, 3, 0), "www.example.test", "CNAME", "cdn.example.net", 420),
        obs("c-obs-3", T(2, 5, 0), "www.example.test", "CNAME", "cdn.example.net", 300),
        obs("c-obs-4", T(2, 9, 0), "www.example.test", "CNAME", "cdn.example.net", 60),

        # 目标 A 错误代 gen1：R=02:02:00, T0=300, E=02:07:00（含非整分钟秒，验证整秒扣减）
        obs("a-obs-1", T(2, 2, 45), "cdn.example.net", "A", "203.0.113.66", 255),
        obs("a-obs-2", T(2, 4, 10), "cdn.example.net", "A", "203.0.113.66", 170),
        obs("a-obs-3", T(2, 6, 50), "cdn.example.net", "A", "203.0.113.66", 10),

        # 目标 A 正确代 gen2：02:07:00 旧缓存到期即刷新，R=02:07:00, E=02:12:00
        obs("a-obs-4", T(2, 7, 30), "cdn.example.net", "A", "203.0.113.10", 270),
        obs("a-obs-5", T(2, 9, 0), "cdn.example.net", "A", "203.0.113.10", 180),

        # 抓包冲突段：第一条自洽（E=03:02:00）；第二条 30s 后剩余 TTL 应为 90 却报 100，
        # 反推 E=03:02:10，且第二条时刻 03:00:30 早于旧代到期 03:02:00 → 重叠冲突
        obs("cf-obs-1", T(3, 0, 0), "conflict.example.test", "A", "198.51.100.20", 120),
        obs("cf-obs-2", T(3, 0, 30), "conflict.example.test", "A", "198.51.100.20", 100),

        # 漏报实例段：抓包自洽 E=04:03:20，但 auth-ghost 负责 example.org 却未报 api 历史
        obs("org-obs-1", T(4, 0, 0), "api.example.org", "A", "203.0.113.77", 200),
        obs("org-obs-2", T(4, 1, 0), "api.example.org", "A", "203.0.113.77", 140),

        # 历史对不上段：E=05:03:00，值 .9 与唯一历史版本 .1 不符
        obs("mm-obs-1", T(5, 0, 0), "mismatch.example.net", "A", "198.51.100.9", 180),
        obs("mm-obs-2", T(5, 1, 0), "mismatch.example.net", "A", "198.51.100.9", 120),
    ]

    incident = {
        "title": "上海递归解析器客户端解析到错误地址 203.0.113.66",
        "root_qname": "www.example.test",
        "wrong_values": ["203.0.113.66"],
        "expected_values": ["203.0.113.10"],
    }

    return SeedBundle(
        instances=instances,
        versions=versions,
        captures={"resolver-shanghai-01": ("上海递归解析器-01", observations)},
        incident=incident,
    )


def headline_inline_payload() -> dict:
    """返回只含主链路（跨实例取回）的无状态排查请求体，供 /docs 一键演示。"""
    seed = build_seed()
    cname_obs = [o for o in seed.captures[seed.resolver_id][1] if o.qname == "www.example.test"]
    a_obs = [o for o in seed.captures[seed.resolver_id][1]
             if o.qname == "cdn.example.net" and o.value == "203.0.113.66"]
    keep_ids = {o.observation_id for o in cname_obs + a_obs}
    return {
        "title": "主链路演示：CNAME 与目标 A 跨实例取回",
        "instances": [i.model_dump() for i in seed.instances if i.instance_id in
                      ("auth-cname-01", "auth-a-01", "auth-a-02", "auth-cname-02")],
        "history": [v.model_dump(mode="json") for v in seed.versions if (v.instance_id, v.version_id) in
                    {("auth-cname-01", "c-v1"), ("auth-cname-02", "c-backup-v1"),
                     ("auth-a-01", "a-good-v1"), ("auth-a-02", "a-bad-v1")}],
        "captures": [o.model_dump(mode="json") for o in seed.captures[seed.resolver_id][1]
                     if o.observation_id in keep_ids],
        "incident": seed.incident,
    }


# ---------------------------------------------------------------------------
# 父区交接核准演示场景
# ---------------------------------------------------------------------------

HANDOVER_ZONE = "example.test"
HANDOVER_NAMES = ["www.example.test", "api.example.test"]
HANDOVER_SWITCH = T(6, 0, 0)
HANDOVER_TTL = 3600          # 旧委派缓存 06:00:00Z → 07:00:00Z
HANDOVER_EXPIRY = T(7, 0, 0)


def build_handover_demo() -> dict:
    """交接核准演示材料：4 台负责该区的实例 + 每名字每实例一个长期 A 版本。

    其中 ``auth-old-outsider`` 虽然写进旧组，但清单里只负责 ``other.test``，
    用于演示“只计清单中负责该区的实例”（它会被忽略且不影响判定）。
    ``auth-new-02`` 故意先不报 ``api.example.test`` 的 A 版本，用于演示
    “新组某名字缺版本 → 断档 → 补齐后恢复有效”。
    """
    def inst(iid: str, name: str, zones: list[str]) -> InstanceIn:
        return InstanceIn(instance_id=iid, name=name, zones=zones,
                          role="authoritative", endpoints=[f"10.60.0.{len(iid)}:53"])

    instances = [
        inst("auth-old-01", "旧组-01", [HANDOVER_ZONE]),
        inst("auth-old-02", "旧组-02", [HANDOVER_ZONE]),
        inst("auth-new-01", "新组-01", [HANDOVER_ZONE]),
        inst("auth-new-02", "新组-02", [HANDOVER_ZONE]),
        inst("auth-old-outsider", "旧组-清单外区域", ["other.test"]),
    ]

    versions: list[VersionIn] = []
    # 4 台区内实例对两个名字都有长期有效 A 版本 → 默认请求可发核准号；
    # 之后演示“更正使覆盖失效 / 再补齐恢复有效”。
    for iid in ("auth-old-01", "auth-old-02", "auth-new-01", "auth-new-02"):
        for idx, qname in enumerate(HANDOVER_NAMES):
            versions.append(VersionIn(
                instance_id=iid, version_id=f"{iid}-v{idx + 1}",
                qname=qname, qtype="A",
                value=f"198.18.{('old','new').index(iid.split('-')[1]) * 3 + int(iid[-1])}.{idx + 1}",
                ttl=300, valid_from=T(0, 0), valid_to=D(8),
                note="交接演示：长窗口版本",
            ))

    request = {
        "title": "example.test 父区委派切换（演示）",
        "zone": HANDOVER_ZONE,
        "names": list(HANDOVER_NAMES),
        "old_group": ["auth-old-01", "auth-old-02", "auth-old-outsider"],
        "new_group": ["auth-new-01", "auth-new-02"],
        "switch_at": "2026-12-06T06:00:00Z",
        "old_delegation_ttl": HANDOVER_TTL,
        "shutdown_at": {
            "auth-old-01": "2026-12-06T07:30:00Z",
            "auth-old-02": None,
            "auth-new-02": "2026-12-06T07:30:00Z",
        },
        "note": "旧委派 TTL 3600s：旧组需覆盖到 06:59:59Z；07:00:00Z 当秒只查新组。",
    }
    return {"instances": instances, "versions": versions, "request": request}

