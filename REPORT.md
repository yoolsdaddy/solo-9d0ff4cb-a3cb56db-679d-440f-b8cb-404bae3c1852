# 实现与实测报告（REPORT）

- 项目：**DNS 答复溯源服务 `dns-answer-trace` v1.0.0**
- 交付形态：FastAPI 应用 + Dockerfile + docker-compose.yml + 53 个 pytest + 两套演示脚本 + 中文 README/OpenAPI 文档
- 工作目录：`/workspace`（git 初始提交为空树，全部代码为本次新增，未提交 commit——用户未要求提交）
- 验证时间：2026-12-06（沙箱内 Python 3.11.2 / Debian 12）

---

## 一、需求对照与实现落点

| 需求（原题要点） | 实现 |
| --- | --- |
| FastAPI 接收权威实例清单 | `PUT/POST /api/v1/instances`，`app/models.py::InstanceIn`（instance_id、名称、zones、端点、标签），`app/store.py::Store.upsert_instances` |
| 接收各版 DNS 答复的生效时段、原始 TTL | `VersionIn`（qname/qtype/value/ttl/valid_from/valid_to/version_id）；`POST /api/v1/history`、`POST /api/v1/history/{id}`；窗口在模型层校验 `valid_to > valid_from` |
| 批查同一递归解析器的抓包摘要 | `POST /api/v1/captures` 上报、`GET /api/v1/captures?resolver_id=` 按时刻排序批查、`GET /api/v1/resolvers`；排查请求以 `resolver_id` 绑定同一解析器 |
| 只看单地址 A、单跳 CNAME | 模型 `qtype: Literal["A","CNAME"]`；A 值按 `ipaddress` 单地址规范化，CNAME 按域名规范化；多跳 CNAME 给 `CNAME_MULTI_HOP_UNSUPPORTED`，目标 A 缺失给 `CNAME_TARGET_A_NOT_CAPTURED` |
| 每次观测带时刻、域名、记录值、剩余 TTL | `CaptureObservationIn` 四要素必填（+可选 observation_id），时间接受 ISO8601（`Z`/偏移/无时区按 UTC） |
| 按整秒扣减 TTL | `app/normalization.py` 统一 epoch 整秒（小数秒截断）；引擎恒等式 `E=t+r`、`R=E-T0`，并对每条观测输出 `remaining_expected vs actual` 校验 |
| 同一条缓存到期前不会刷新 | 先按 `(value, E)` 聚类缓存代；相邻代做重叠检测（新代首条时刻 < 旧代 E → `CAPTURE_CONFLICT_OVERLAPPING_GENERATIONS`）；候选匹配时要求 `R >= 旧代 E`，否则记 `REFRESH_BEFORE_PREVIOUS_EXPIRY` 拒绝 |
| 别名和目标 A 可分开从不同实例取回 | `engine._build_chain` 关联 CNAME 段与其目标 A 段，比较候选实例集合，输出 `CROSS_INSTANCE_RETRIEVAL` 与配对（实例/版本/两个取回时刻）；演示场景中为 `auth-cname-01` → `auth-a-02` |
| 为每段答复列出能解释整批抓包的实例、版本、取回时刻 | 每个段→缓存代→`explanations[]`（instance_id/name/version_id/revision/ttl_original/valid 窗口/retrieval_time/expiry_time/逐点 TTL 校验）；单代时段的 `segments[].explanations` 即“解释整批”的候选全集；多代（跨刷新）逐代列出 |
| 找不到时指出抓包冲突 / 漏报实例 / 对不上历史 | 诊断码体系见 `README §1` 与 `GET /api/v1/meta`：冲突三类码；`MISSING_INSTANCE_HISTORY` 点名清单内负责该 zone 却零报送的实例；`INSTANCE_NOT_LISTED_OR_NO_HISTORY`；`HISTORY_RECORD_MISMATCH` 附 `near_misses` 与每项失败原因（VALUE_MISMATCH / TTL_REMAINING_EXCEEDS_ORIGINAL / RETRIEVAL_OUTSIDE_EFFECTIVE_WINDOW / REFRESH_BEFORE_PREVIOUS_EXPIRY） |
| 可补报或更正单台实例历史；错误更新保留原历史 | 补报原子写入（未知实例 422、重复版本 409，整批回滚）；`PUT /history/{instance}/{version}` 更正把旧版完整快照写入 `revisions` 审计链、`revision+1`；校验失败 422 且当前记录不变，拒绝事件入 `/history/audit`。测试 `test_correction_keeps_original_and_new_batch_uses_new_set` 全链路锁定 |
| 整批排查使用同一份报告集合 | 每次排查取 `Store.current_report_set()` 内容哈希快照 `rs-<hash>`；内联请求用 `rs-inline-<hash>`；报告内嵌 `report_set_id` 并持久化，`GET /investigations/{id}` 可复现；更正产生新集合，旧报告不可变（测试断言旧报告仍为旧 TTL/旧 R/旧 rs） |
| Docker Compose 启动、从 /docs 演示 | `Dockerfile`（python:3.11-slim、非 root、HEALTHCHECK、CMD uvicorn）、`docker-compose.yml`（8000 端口、命名卷 `dns-trace-data`、`DNS_TRACE_STATE_FILE=/data/state.json`、`DNS_TRACE_SEED_DEMO=1`、healthcheck）；根路径中文落地页，`/docs` 为中文 Swagger UI，全部接口有中文 description 与示例；`scripts/demo_walkthrough.sh`、`scripts/demo_api.py`、`scripts/demo_handover.sh` |
| 完工前核对改动、实测跨实例与冲突、写清实现/实测/余项 | 本报告；53 个测试全部真实运行；三个演示脚本对真实 uvicorn 进程跑通；Compose 文件用真实 Compose 解析器校验；过程中发现并修复 9 类问题（见 §4） |
| **父区交接核准：提交区名 / A 记录名 / 新旧组 / 切换时刻 / 旧委派 TTL / 停机时刻（可空）** | `POST /api/v1/handover/approvals`，`app/handover.py::HandoverSpec` + `evaluate_handover`；`HandoverRequestIn` 校验名字必须属于 zone、停机键必须属于两个组 |
| **只计清单中负责该区的实例** | `_split_group` / `_membership_reason`：不在清单（`NOT_IN_INVENTORY`）或 zones 未覆盖该区（`ZONE_NOT_IN_RESPONSIBILITY`）的成员被剔除，响应 `ignored_instances` 列出原因 |
| **切换 → 旧委派缓存到期前，每名字在新旧两组都要有未停机且当时有生效 A 版本的实例** | 旧组窗口 `[switch, switch+TTL)`、新组窗口 `[switch, switch+TTL]`；`_coverage` 逐成员判定停机（半开）+ A 版本生效（半开） |
| **到期当秒只查新组** | 旧组窗口上界为 `expiry-1`，新组上界为 `expiry`；`checked_window` 明确给出 `until_exclusive` / `until_inclusive` |
| **有断档报最早时刻、域名、组别** | `gaps[]`（每段连续断档只报起点）+ `first_gap`，按 `(at, group, name_index)` 排序；HTTP 422 `HANDOVER_GAP` 的 `error.details.first_gap` |
| **全部通过才发核准号** | 仅 `valid` 时生成 `ho-<sha256>` 并持久化；断档时不发号（列表 `count=0`），被拒事件入审计 |
| **登记前清单/历史有新提交，以新资料判定** | `register_handover` 在同一把存储锁内取 `current_report_set()`；测试 `test_registration_uses_latest_inventory_and_history` 验证“先缺版本不发号 → 补报后发号” |
| **按号查询反映当时完整清单与历史；断档报失效和位置；补齐恢复有效** | `evaluate_handover_now` 用当前完整清单与历史重评估（`queried_with=current_inventory_and_history`）；`first_gap` 报位置；登记时完整快照作审计（`audit_snapshot`） |
| **重启后还可按号查询** | 核准记录（规格 + 判定基准 + 快照）写入 `state.json`；真实 uvicorn 重启实测按号查询仍 200/valid |

---

## 二、实现结构与关键算法

```
app/normalization.py   域名/IP 规范化、ISO→UTC→整秒 epoch、iso_z、zone 包含
app/models.py          Pydantic v2 模型 + 语义校验（窗口、值类型、请求来源）
app/engine.py          纯函数溯源引擎（不依赖 FastAPI，可单测）
app/store.py           线程安全 Store：清单/历史/审计/抓包/报告/报告集合快照 + JSON 原子持久化
app/seed.py            确定性演示场景（固定 2026-12-06 UTC 时间线 + 交接核准演示材料）
app/handover.py        交接核准评估：成员过滤、覆盖窗口、断档定位、规格/快照持久化
app/main.py            FastAPI 工厂 create_app(store=...)、21 个路径 / 27 个方法操作、统一错误体、lifespan 种子、中文 OpenAPI
scripts/demo_api.py    httpx 全流程演示
scripts/demo_walkthrough.sh  curl+jq 全流程演示
scripts/demo_handover.sh    交接核准 curl+jq 演示（发号 / 旧组提前停机 / 失效 / 恢复）
tests/                 53 个测试（5 个文件）
```

### 2.1 TTL 反推（服务的数学核心）

同一缓存代内，递归解析器只在取回时刻 `R` 拿到一次原始 TTL `T0`，之后按整秒
递减。对观测 `(t_i, r_i)`：

```
E_i = t_i + r_i            # 该观测反推的缓存到期时刻
同代必须 E_i 全相等          # 等价于 r_{i+1} = r_i - (t_{i+1}-t_i)
R = E - T0                 # 取回时刻（与具体观测无关）
r_expected(i) = E - t_i    # 逐点复核，必须等于实测 r_i
```

匹配历史版本时再校验 `R ∈ [valid_from, valid_to)`（默认半开，
`options.window_boundary="closed"` 可改闭区间）、`max(r_i) ≤ T0`、
`R ≥ 上一缓存代 E`。这样**批内多条观测共同把 `R` 钉死**，而不是用单条猜测。

### 2.2 聚类与冲突判定

- 排序后以 `(规范化记录值, E)` 为键有序切代：值变或 E 跳变即新一代
  （对应到期后重新取回，可能换到另一实例/版本）。
- 纯抓包冲突：同一 epoch 秒同段出现不同值/不同 E → `SAME_INSTANT`；
  相邻代时间重叠（新代首条早于旧代 E）→ `OVERLAPPING_GENERATIONS`；
  同代相邻斜率不符（防御分支）→ `TTL_SLOPE`。
- 有硬冲突的段状态为 `conflict`，仍输出各代候选与被拒原因，但诊断优先提示
  先核对抓包。

### 2.3 诊断分类的优先级

某代无候选时：若同段已有抓包冲突 → `NO_EXPLANATION_DUE_TO_CAPTURE_CONFLICT`；
否则找“清单中 zones 覆盖该域名、但对该 `(qname,qtype)` 零报送”的实例 →
`MISSING_INSTANCE_HISTORY`（点名）；若该段有历史但无一全匹配 →
`HISTORY_RECORD_MISMATCH`（返回 near_misses 及失败原因）；
若既无区域实例也无历史 → `INSTANCE_NOT_LISTED_OR_NO_HISTORY`。

### 2.4 存储与“同一份报告集合”
- 所有写操作在 `threading.RLock` 内先构造/校验全部新数据，再落内存与磁盘；
  `StoreError` 统一映射 HTTP 状态码与错误码，被拒写尝试写审计。
- JSON 持久化用 `*.json.tmp + os.replace` 原子替换；容器中挂命名卷。
- `current_report_set()` 以实例+记录的规范化 JSON 的 SHA256 前 12 位命名并缓存
  快照对象；排查报告保存完整结果，`GET /investigations/{id}` 随时取回。

### 2.5 交接核准的覆盖判定

```
旧组窗口 = [S, S+TTL)        新组窗口 = [S, S+TTL]
S = 切换时刻（整秒）          TTL = 旧委派 TTL
对每个名字 n、每个被计入的实例 i：
    可用(i, n, t) ⇔ (停机(i) 为空或 t < 停机(i)) 且 ∃版本 [vf, vt)：vf <= t < vt
组覆盖(group, n, t) ⇔ ∃i ∈ 组且清单负责该区：可用(i, n, t)
断档 ⇔ 某组在窗口内某秒组覆盖为假；报该组覆盖由真变假的第一个边界秒
```

- 逐秒扫描在 TTL 很大时不可行，因此只检查**状态可能变化的边界**：切换时刻、
  窗口终点、A 版本起止、实例停机时刻（`_candidate_instants`）。覆盖只在这些
  边界改变，最早的假覆盖必然出现在边界上。
- 同一段连续断档只在起点报一次（`prev_covered` 由真变假时记录）。
- 停机半开、版本窗口半开，均与项目其他模块口径一致。

---

## 三、实测记录（均为本会话真实执行）

### 3.1 自动化测试

命令：

```bash
/tmp/venv/bin/python -m pytest tests -v
```

结果（完整 53 项全部 PASSED，本会话最终以 53 passed / 1.70s 复跑确认）：

```
platform linux -- Python 3.11.2, pytest-8.3.4, pluggy-1.7.0
configfile: pyproject.toml
collected 53 items
tests/test_api.py .............            (13)
tests/test_engine.py ............          (12)
tests/test_handover.py ................... (19)
tests/test_normalization.py .........      (9)
tests/test_persistence.py ..               (2)
============================== 53 passed in 1.63s ==============================
```

交接核准新增 19 项测试（`tests/test_handover.py`），其中直接对应用户点名的规则：

- `test_old_group_shutdown_before_expiry_breaks_handover`：旧组提前停机 →
  `invalid`，最早断档为停机当秒、组别 `old`，成员状态全为 `SHUT_DOWN`。
- `test_startup_window_uses_exclusive_expiry_and_checks_new_group_at_expiry`：
  旧组窗口半开；到期当秒只查新组（新组当秒停机即断档）。
- `test_zero_ttl_only_checks_new_group_at_switch`：TTL=0 时旧组窗口为空。
- `test_missing_version_in_new_group_reports_new_group_gap` 与
  `test_no_counted_instance_is_its_own_reason`：断档原因区分。
- `test_continuous_gap_reported_once_per_name_and_group`：连续断档只报起点。
- `test_approval_issued_and_queryable` / `test_gap_denies_approval_with_earliest_position`：
  全通过才发号；有断档 422 不发号且列表为空。
- `test_correction_invalidates_then_fix_restores`：更正造成断档 → 按号查询
  `invalid` 并报断档位置；补齐 → 同一核准号恢复 `valid`。
- `test_registration_uses_latest_inventory_and_history`：登记前补报缺版本，
  以新资料判定并发号。
- `test_restart_keeps_approval_and_query_uses_latest_full_history`：状态文件
  重启后按号查询仍可用，且再次更正失效 / 补齐恢复仍生效。
- `test_request_validation_rejects_name_outside_zone`：名字不属于 zone → 422。
- `test_enough_old_instances_survive_early_shutdown_of_one`：旧组另一台仍覆盖时不断档。

覆盖的关键场景（与题目要求直接对应）：

- `test_cross_instance_cname_and_target_a_from_different_instances`：内联主链路
  断言 CNAME 唯一候选 `auth-cname-01/c-v1 @ 2026-12-06T02:00:00Z`（T0=600），
  错误 A 唯一候选 `auth-a-02/a-bad-v1 @ 02:02:00Z`（T0=300，
  `is_wrong_value=true`），`chain.cross_instance=true`，
  `WRONG_ANSWER_ATTRIBUTED` 命中。
- `test_capture_conflict_overlapping_generations` 与
  `test_same_instant_different_values_is_hard_conflict`：两类抓包冲突；
  并断言第二代候选因 `REFRESH_BEFORE_PREVIOUS_EXPIRY` 被拒。
- `test_missing_instance_in_inventory_naming_ghost`：点名 `auth-ghost`。
- `test_history_record_mismatch_reports_closest_version`：`.9` vs 历史 `.1`，
  near_misses 带 `VALUE_MISMATCH`。
- `test_ttl_decay_pins_retrieval_time_with_whole_seconds`：含 `02:03:30`
  非整分钟观测，精确反推 `R=02:00:00`。
- `test_refresh_exactly_at_previous_expiry_is_legal`：`R2 == E1` 边界合法，
  两代分别归 `auth-bad`/`auth-good`。
- `test_effective_window_boundary_half_open_vs_closed`：`R` 恰等于 `valid_to`
  时默认拒绝、closed 选项接受。
- `test_two_instances_identical_history_yields_ambiguous_candidates`：等价双实例
  → `ambiguous` 且两个候选都列出。
- `test_correction_keeps_original_and_new_batch_uses_new_set`：TTL 300→240
  后取回时刻 `01:58:20Z → 01:59:20Z`；修订链保留 `previous.ttl=300`；
  非法窗口更正 422 且 revision 不变；不存在版本 404；旧报告不可变。
- `test_unknown_instance_history_rejected_and_original_store_kept`、
  `test_batch_atomic_on_duplicate_version`、
  `test_capture_idempotent_ingest_and_replace`、
  `test_store_state_file_roundtrip`、
  `test_compose_and_dockerfile_present_and_consistent`、
  `test_health_docs_and_openapi` 等 API/持久化/清单一致性测试。

运行时依赖按 `requirements.txt` 钉版安装并实测导入：
fastapi 0.115.6 / starlette 0.41.3 / uvicorn 0.34.0（standard  extras 含
uvloop 0.23、httptools 0.9、watchfiles 1.3、websockets 17.4）/
pydantic 2.10.4 / pydantic-core 2.27.2。

### 3.2 真实 uvicorn 进程 + HTTP 演示

以与 Docker CMD 相同的方式启动（`python -m uvicorn app.main:app
--host 127.0.0.1 --port 8000`，带 `DNS_TRACE_STATE_FILE` 与
`DNS_TRACE_SEED_DEMO=1`）：

```
GET /health → 200
{"status":"ok","version":"1.0.0","seed_on_start":true,
 "counts":{"instances":7,"history_versions":6,"resolvers":1,"reports":0,"revisions":0}}
GET /docs → 200 text/html（页面标题“DNS 答复溯源 API”）
GET /openapi.json → 200，OpenAPI 中 21 个路径（27 个方法操作）全部注册
```

`./scripts/demo_walkthrough.sh`（curl+jq）与
`PYTHONPATH=/tmp/pylibs python3 scripts/demo_api.py`（httpx）均以
`EXIT=0` 跑完全流程。核心实测输出摘录：

```
汇总：observation_count=15 segment_count=5 generation_count=7
      explained_segments=2 conflict_segments=1 unexplained_segments=2
      cross_instance_chains=1
findings_by_code: CAPTURE_CONFLICT_OVERLAPPING_GENERATIONS=1
                  CROSS_INSTANCE_RETRIEVAL=1
                  HISTORY_RECORD_MISMATCH=1
                  MISSING_INSTANCE_HISTORY=1
                  NO_EXPLANATION_DUE_TO_CAPTURE_CONFLICT=1
                  WRONG_ANSWER_ATTRIBUTED=1

[cdn.example.net A] 候选: auth-a-02/a-bad-v1 R=2026-12-06T02:02:00Z T0=300 wrong=true
[cdn.example.net A] 候选: auth-a-01/a-good-v1 R=2026-12-06T02:07:00Z T0=300
[www.example.test CNAME] 候选: auth-cname-01/c-v1 R=2026-12-06T02:00:00Z T0=600
链路 www.example.test -> cdn.example.net: cross_instance cross=true
  CNAME: auth-cname-01/c-v1 @ 02:00:00Z ==> A: auth-a-02/a-bad-v1 @ 02:02:00Z

[MISSING_INSTANCE_HISTORY] ... 实例 auth-ghost ... 没有报送 api.example.org A 的任何历史版本 ...
[HISTORY_RECORD_MISMATCH] ... mismatch.example.net ... 抓包值 198.51.100.9 ... 无法被任何已报送版本同时满足 ...
[CAPTURE_CONFLICT_OVERLAPPING_GENERATIONS] conflict.example.test ... 03:00:30 的观测出现在旧代到期 03:02:00 之前 ...
[WRONG_ANSWER_ATTRIBUTED] 错误地址 203.0.113.66 可归因于实例 auth-a-02 版本 a-bad-v1
                          （取回 02:02:00Z，到期 02:07:00Z，批内剩余 TTL 全部吻合）
```

冲突专项内联载荷（4 条观测）还实测触发了同一秒双值冲突：

```
[CAPTURE_CONFLICT_SAME_INSTANT] 2026-12-06T04:00:00Z 同一时刻对 dup.cf.test A
  出现不一致摘要（值 ['203.0.113.1','203.0.113.2']，到期 ['04:04:40','04:05:00']）
```

更正流程实测（脚本第 8 步，对独立实例 `auth-demo-fix/fix-v1`）：

```
更正前：T0=300 取回时刻=2026-12-06T01:58:20Z 报告集合=rs-e0742d6eaecb
更正响应：revision 1 -> 2
非法更正 HTTP 422：VALIDATION_ERROR（原历史保留）
更正后：T0=240 rev=2 取回时刻=2026-12-06T01:59:20Z 报告集合=rs-1dbf6c129e67
修订链保留原历史：previous.ttl=300 current.ttl=240
旧报告 inv-df8ee6a03713 不可变：仍为 T0=300 R=2026-12-06T01:58:20Z / 集合 rs-e0742d6eaecb
```

### 3.3 持久化/重启实测

用 `/tmp/dns-trace/state.json` 作为状态文件启动→跑演示产生数据→SIGTERM 停止→
同文件重启：`/health` 显示 `history_versions=7、resolvers=2、reports=5、
revisions=1`；`GET /investigations` 能列出 5 份报告，`/history/revisions`
能读到 `auth-demo-fix/fix-v1 rev1→2 ttl300→240`，两个解析器抓包计数
（15 / 2）完整恢复。另用全新目录 `/tmp/dns-trace-fresh` 以最终代码启动于
8011 端口：首启自动播种（7/6/1）、状态文件落盘 6.5KB、`/docs` 200、
内联主链路排查返回 `cross_instance=true、wrong=1`，且内联集合哈希
`rs-inline-1ea2a5cd1159` 与早先运行完全一致（内容寻址可复现）。

### 3.4 Docker Compose 清单校验（本沙箱无 daemon，见 §5 余项）

沙箱内没有 docker 二进制/ socket，且非特权 `unshare -Urm` 被
`Operation not permitted` 拒绝，无法运行 dockerd。为仍核对交付清单，从
`download.docker.com` 下载官方 `docker-compose-plugin_5.8.1` deb 并解包出
真实 Compose 二进制（`Docker Compose version v5.8.1`），执行：

```bash
docker-compose -f /workspace/docker-compose.yml config   # EXIT=0
```

渲染结果确认：服务 `dns-trace`、`build.context=/workspace dockerfile=Dockerfile`、
`ports: published "8000" target 8000`、环境变量三项、命名卷
`dns-trace-data → /data`、healthcheck（python urllib 访问 /health）、
`restart: unless-stopped` 均被解析接受。`tests/test_persistence.py` 也对
Compose/Dockerfile/requirements 的关键一致性做了断言并通过。

### 3.5 交接核准实测（真实 uvicorn 进程 + curl/jq）

用与 Docker CMD 相同的方式启动（`DNS_TRACE_STATE_FILE=/tmp/dnstrace-h2/state.json`，
`localhost:8012`），执行 `scripts/demo_handover.sh`（等价 /docs 演示）：

```
POST /api/v1/demo/handover-scenario → loaded，5 台实例 / 8 个版本
POST /api/v1/handover/approvals      → approval_id=ho-40b08736d994489d status=valid
POST /api/v1/demo/handover-break     → auth-new-01/02 更正（revision 2）
GET  /api/v1/handover/approvals/ho-40b08736d994489d
     → status=invalid
       first_gap = {at: 2026-12-06T06:00:00Z, qname: api.example.test,
                    group: new, reason: NO_AVAILABLE_INSTANCE_WITH_EFFECTIVE_A,
                    member_states: 两台新组实例 NO_EFFECTIVE_A_VERSION}
POST /api/v1/demo/handover-fix       → 再次更正（revision 3）
GET  /api/v1/handover/approvals/ho-40b08736d994489d
     → status=valid（message 说明旧组覆盖至 06:59:59Z）
```

**旧组提前停机（用户点名场景）**，独立进程 8013：

```
POST /handover/approvals  shutdown_at 两台旧组均 06:31:00Z（早于 07:00 到期）
→ HTTP 422 HANDOVER_GAP
  first_gap = {at: 2026-12-06T06:31:00Z, qname: www.example.test,
               group: old, reason: NO_AVAILABLE_INSTANCE_WITH_EFFECTIVE_A}
GET  /handover/approvals → count=0（未发号）
```

**重启后按号查询**（同一状态文件 8012 重启）：

```
GET /api/v1/handover/approvals → count=1，ho-40b08736d994489d
GET /api/v1/handover/approvals/ho-40b08736d994489d
→ 200 {status: valid, queried_with: current_inventory_and_history,
       audit_snapshot: {instance_count: 5, history_version_count: 8}}
GET /docs → 200
GET /openapi.json → 6 个 handover 路径全部注册
```

**更正后失效**（用户点名场景）已在 `test_correction_invalidates_then_fix_restores`
与上面 break/fix 实测中覆盖：`invalid` 时 `first_gap` 精确到切换时刻
`06:00:00Z` / `api.example.test` / `new`，补齐后同一核准号恢复 `valid`。

### 3.6 静态核对

- `python3 -m compileall app scripts tests` 全部通过；
- 最终 `pytest` 53 passed；
- 交付文件 26 个（见 `git status`：全部为新增未跟踪文件，`.gitignore` 已忽略
  `__pycache__/.pytest_cache` 等）。

---

## 四、自查中发现并修复的问题（核对改动的真实记录）

1. **演示种子 TTL 算术写错**：初版 `a-obs-5`（02:09:00）给了 `remaining=210`，
   与目标到期 E=02:12:00 不自洽（应为 180）；冒烟测试立刻产出一个多余的第三
   缓存代和假冲突。已改为 180，重跑后 cdn 段为干净的两代合法刷新。
2. **`iso_z()` 无参调用报错**：存储层用 `iso_z()` 取当前时间但函数要求参数；
   改为 `value=None` 时返回当前 UTC 秒级时间。
3. **内联报告集合用 `dataclasses.asdict` 处理 Pydantic 模型** →
   `TypeError: asdict() should be called on dataclass instances`（被
   `test_inline_investigation_endpoint` 与引擎跨实例测试捕获）；改用
   `model_dump(mode="json")`。
4. **根路径行为与测试预期不一致**：实现选择了更适合演示的中文 HTML 落地页
   （含 /docs 入口与步骤），把原“重定向”测试改为断言落地页内容。
5. **Dockerfile 断言字符串与 exec 形式 CMD 不匹配**：测试改为断言
   `'"app.main:app"'` 与 `'"uvicorn"'`。
6. **FastAPI `on_event("startup")` 弃用告警**：迁移到 `lifespan` 上下文。
7. **更正测试的抓包 TTL 与更正后 TTL 矛盾**：原观测首条 remaining=300，
   把 TTL 更正为 240 后会触发 `TTL_REMAINING_EXCEEDS_ORIGINAL`；重新设计为
   E=02:03:20、remaining 200/140，使 T0=300/240 都成立且取回时刻按预期
   从 01:58:20 移到 01:59:20。
8. **演示脚本误用 `PUT /instances` 追加实例**：PUT 语义是整体替换；重启
   持久化实测后 `/health` 出现 `instances=1`（只剩更正演示实例）暴露了该
   脚本错误。已把脚本改为 `POST`（merge），并新增
   `test_post_instances_merges_while_put_replaces` 锁定两种语义。
9. **交接核准自查修复**：
   - `spec_from_canonical` 初版用 `__import__("datetime")` 并直接对
     `None`/字符串做 int 转换，`None` 停机值会抛异常；改为显式 `datetime`
     导入并分支处理 `None`。
   - 断档初版“整个窗口报一次”掩盖了窗口中途停机；改为按**每个边界秒**判断
     覆盖由真变假，并补齐“连续断档只报起点”。
   - 登记响应初版复用 `evaluate_handover_now`（按当前资料），登记与查询语义
     混在一起；拆为 `issue_handover_response`（登记时判定）与
     `evaluate_handover_now`（按号查询用当前完整资料）。
   - `StoreError` 增加可选 `details`，让 422 断档响应能带 `first_gap`；
     不改动原有错误体形状。
   - 演示夹具初版把新组 api 版本全缺，导致默认演示不能发号；改为默认可发号，
     用 break/fix 展示失效—恢复（更贴合“更正后失效 / 补齐恢复”）。

---

## 五、余项与限制（如实说明）

1. **Docker 镜像未在本沙箱实际 build/run**：环境无 Docker daemon、无 docker
   CLI、无 `/run/docker.sock`，且非特权用户命名空间被 seccomp/策略禁止
   （`unshare -Urm` → Operation not permitted），无法启动 rootless dockerd。
   已完成的替代验证：真实 Compose v5.8.1 解析 `config` 通过；Dockerfile 的
   基础镜像 `python:3.11-slim-bookworm` 与钉版依赖在本机 Python 3.11.2
   上按相同版本安装并由 uvicorn 实际运行、53 个测试通过；Dockerfile 仅使用
   标准写法与 slim 镜像内自带的 python。**在有 Docker 的环境执行
   `docker compose up --build` 即可做最终镜像级验证**（预期 8000 端口、
   `/docs`、自动种子均与本地一致）。
2. **Swagger UI 静态资源走 CDN**：FastAPI 默认从 jsdelivr 加载
   swagger-ui JS/CSS；本沙箱实测 CDN 可达（200），但若评审浏览器处于离线
   网络，/docs 页面框架仍在、OpenAPI JSON 与所有 API 可用；如需完全离线，
   可后续把 swagger-ui-dist  vendoring 进 `app/static` 并自定义 docs 路由。
3. **输入是“抓包摘要”而非原始 pcap**：服务不解析 pcap/不主动抓包；摘要由
   上游抓包管道生成后 POST。若需要，可加 `scripts/pcap_to_summaries.py`
   （tshark/scapy）把 DNS 响应转成 `CaptureObservationIn`。
4. **时间口径**：按整秒 epoch 精确匹配；若上游抓包时间戳与 TTL 扣减存在
   亚秒/时钟偏差，当前默认零容差（题目明确“按整秒扣减”）。已预留
   `options` 扩展位（窗口边界已实现），后续可加 `ttl_tolerance_seconds`。
5. **存储为单机 JSON 文件**（带锁、原子写、命名卷持久化），适合值班演示与
   中小批量；多副本/高可用与认证授权未包含在本次范围。交接核准的“登记时快照”
   仅作审计留档；按号查询按题目要求用**当前完整清单与历史**重新评估。
6. **交接核准的判定口径**：只检查 `names` 列出的 A 记录名；不自动枚举区内
   全部名字（题目要求“提交区内必须能解析的 A 记录名”）。停机与生效窗口均按
   半开区间；若组织内部对“停机当秒”有不同口径，需在后续版本增加选项。
7. **归因输出是候选集而非司法结论**：当多台实例报送了完全等价的历史时服务
   标记 `ambiguous` 并全部列出；最终定责需结合权威侧访问日志/选路日志
   （这也是 `/api/v1/meta` 与结论中给出的建议）。
8. 未创建 git commit（用户未要求）；所有改动在工作区，可直接 `git add` 后
   按仓库规范提交。

---

## 六、复现实验的最短命令

```bash
# Docker（评审/交付环境）
docker compose up --build -d
open http://localhost:8000/docs
# 选 POST /api/v1/investigations 第一个示例（整批溯源）
# 或按 README §4.5：POST /api/v1/demo/handover-scenario → GET /api/v1/demo/handover-request
#            → POST /api/v1/handover/approvals（交接核准）

# 交接核准命令行演示
./scripts/demo_handover.sh

# 或本地
pip install -r requirements.txt -r requirements-dev.txt
DNS_TRACE_SEED_DEMO=1 uvicorn app.main:app --host 0.0.0.0 --port 8000
pytest -q
python3 scripts/demo_api.py
./scripts/demo_walkthrough.sh
```
