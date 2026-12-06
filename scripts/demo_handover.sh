#!/usr/bin/env bash
# 父区委派交接核准：curl + jq 演示（与 /docs 中的交接核准演示步骤等价）。
# 用法： BASE_URL=http://127.0.0.1:8000 ./scripts/demo_handover.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

echo "==> 0. 等待服务健康：$BASE_URL/health"
for i in $(seq 1 30); do
  if curl -fsS "$BASE_URL/health" >/dev/null 2>&1; then break; fi
  sleep 1
done

echo; echo "==> 1. 载入交接核准演示实例与历史（合并，不重置其它数据）"
curl -fsS -X POST "$BASE_URL/api/v1/demo/handover-scenario" | jq .

echo; echo "==> 2. 申请核准（全通过才发号）"
curl -fsS "$BASE_URL/api/v1/demo/handover-request" > "$TMP_DIR/req.json"
curl -fsS -X POST "$BASE_URL/api/v1/handover/approvals" \
  -H 'Content-Type: application/json' -d @"$TMP_DIR/req.json" > "$TMP_DIR/approval.json"

STATUS="$(jq -r '.status' "$TMP_DIR/approval.json")"
if [ "$STATUS" != "valid" ]; then
  echo "未发放核准号："
  jq '{message, first_gap}' "$TMP_DIR/approval.json"
  exit 1
fi
APPROVAL_ID="$(jq -r '.approval_id' "$TMP_DIR/approval.json")"
echo "核准号：$APPROVAL_ID"
jq '{approval_id, status, switch_at, expiry_at,
     counted: .counted_instances, ignored: .ignored_instances}' "$TMP_DIR/approval.json"

echo; echo "==> 3. 演示“旧组提前停机”不发号（旧组 06:31:00 即停机，早于 07:00 到期）"
jq '.shutdown_at = {"auth-old-01": "2026-12-06T06:31:00Z",
                   "auth-old-02": "2026-12-06T06:31:00Z"}' "$TMP_DIR/req.json" > "$TMP_DIR/bad.json"
HTTP_CODE="$(curl -sS -o "$TMP_DIR/gap.json" -w '%{http_code}' \
  -X POST "$BASE_URL/api/v1/handover/approvals" \
  -H 'Content-Type: application/json' -d @"$TMP_DIR/bad.json")"
echo "HTTP $HTTP_CODE"
jq '{code: .error.code, first_gap: .error.details.first_gap}' "$TMP_DIR/gap.json"

echo; echo "==> 4. 更正使新组交接窗口断档 → 按号查询报失效"
curl -fsS -X POST "$BASE_URL/api/v1/demo/handover-break" | jq .
curl -fsS "$BASE_URL/api/v1/handover/approvals/$APPROVAL_ID" > "$TMP_DIR/invalid.json"
jq '{approval_id, status, first_gap}' "$TMP_DIR/invalid.json"

echo; echo "==> 5. 补齐 → 同一核准号按号查询恢复有效"
curl -fsS -X POST "$BASE_URL/api/v1/demo/handover-fix" | jq .
curl -fsS "$BASE_URL/api/v1/handover/approvals/$APPROVAL_ID" > "$TMP_DIR/valid.json"
jq '{approval_id, status, message, queried_with}' "$TMP_DIR/valid.json"

echo; echo "==> 演示完成。打开 $BASE_URL/docs 的 “5. 父区交接核准” 继续手工试用。"
