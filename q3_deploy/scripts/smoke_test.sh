#!/usr/bin/env bash
# 通过 nginx 跑完一个批次：upload -> OCR -> 两级审核 -> export -> delivery。
# 保留 mock 默认失败率；对可重试的 OCR/交付失败做有限重试。
set -euo pipefail

trap 'echo "smoke_test.sh failed at line $LINENO" >&2' ERR

BASE=${BASE:-http://localhost:8080}
MAX_WAIT=${MAX_WAIT:-180}
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
CSV=${CSV:-"$REPO_ROOT/data/account_applications.csv"}

for command_name in curl python3; do
    if ! command -v "$command_name" >/dev/null 2>&1; then
        echo "smoke_test.sh: $command_name is required" >&2
        exit 1
    fi
done

if [ ! -f "$CSV" ]; then
    echo "smoke_test.sh: CSV not found: $CSV" >&2
    exit 1
fi

jget() {
    # 路径只由本脚本提供，例如 '["id"]' 或 '["items"][0]["id"]'。
    python3 -c 'import json,sys; data=json.load(sys.stdin); print(eval("data"+sys.argv[1]))' "$1"
}

wait_processing() {
    local batch_id=$1
    local batch
    local i
    for ((i = 1; i <= MAX_WAIT; i++)); do
        batch=$(curl -fsS --max-time 10 "$BASE/api/batches/$batch_id")
        if [ "$(printf '%s' "$batch" | jget '["case_counts"]["processing"]')" -eq 0 ]; then
            printf '%s' "$batch"
            return 0
        fi
        sleep 1
    done
    echo "smoke_test.sh: batch $batch_id still processing after ${MAX_WAIT}s" >&2
    return 1
}

echo "[1/6] upload $CSV"
UPLOAD=$(curl -fsS --max-time 60 -X POST "$BASE/api/batches" -F "file=@${CSV}")
BATCH_ID=$(printf '%s' "$UPLOAD" | jget '["id"]')
ACCEPTED=$(printf '%s' "$UPLOAD" | jget '["accepted_rows"]')
REJECTED=$(printf '%s' "$UPLOAD" | jget '["rejected_rows"]')
echo "batch=$BATCH_ID accepted=$ACCEPTED rejected=$REJECTED"

echo "[2/6] process OCR"
curl -fsS --max-time 10 -X POST "$BASE/api/batches/$BATCH_ID/process" >/dev/null
BATCH=$(wait_processing "$BATCH_ID")

for attempt in 1 2 3; do
    DONE=$(curl -fsS --max-time 10 "$BASE/api/batches/$BATCH_ID/cases?status=ocr_done&page_size=1" | jget '["total"]')
    if [ "$DONE" -gt 0 ]; then
        break
    fi
    echo "no ocr_done case yet; retrying retryable OCR failures (round $attempt)"
    RETRY_IDS=$(curl -fsS --max-time 10 "$BASE/api/batches/$BATCH_ID/cases?status=ocr_failed&page_size=100" | python3 -c '
import json
import sys

data = json.load(sys.stdin)
retryable = {"transient", "timeout", "network"}
print(" ".join(
    item["id"] for item in data["items"]
    if item["ocr_failure_kind"] in retryable
))
')
    if [ -z "$RETRY_IDS" ]; then
        echo "smoke_test.sh: no retryable OCR failures and no ocr_done case" >&2
        exit 1
    fi
    for case_id in $RETRY_IDS; do
        curl -fsS --max-time 10 -X POST "$BASE/api/cases/$case_id/retry-ocr" >/dev/null
    done
    curl -fsS --max-time 10 -X POST "$BASE/api/batches/$BATCH_ID/process" >/dev/null
    BATCH=$(wait_processing "$BATCH_ID")
done

DONE=$(curl -fsS --max-time 10 "$BASE/api/batches/$BATCH_ID/cases?status=ocr_done&page_size=1" | jget '["total"]')
if [ "$DONE" -eq 0 ]; then
    echo "smoke_test.sh: no successfully OCR'd case to review" >&2
    exit 1
fi
CASE_ID=$(curl -fsS --max-time 10 "$BASE/api/batches/$BATCH_ID/cases?status=ocr_done&page_size=1" | jget '["items"][0]["id"]')

echo "[3/6] approve case $CASE_ID at stages 1 and 2"
for stage in 1 2; do
    curl -fsS --max-time 10 -X POST "$BASE/api/cases/$CASE_ID/review" \
        -H 'Content-Type: application/json' \
        -d "{\"stage\":$stage,\"decision\":\"approve\"}" >/dev/null
done

echo "[4/6] export batch $BATCH_ID"
EXPORT=$(curl -fsS --max-time 90 -X POST "$BASE/api/batches/$BATCH_ID/export")
EXPORT_ID=$(printf '%s' "$EXPORT" | jget '["id"]')
DELIVERY_STATUS=$(printf '%s' "$EXPORT" | jget '["delivery"]["status"]')
if [ "$DELIVERY_STATUS" != "delivered" ]; then
    echo "delivery status is $DELIVERY_STATUS; retrying delivery"
    for attempt in 1 2 3; do
        EXPORT=$(curl -fsS --max-time 90 -X POST "$BASE/api/exports/$EXPORT_ID/deliver")
        DELIVERY_STATUS=$(printf '%s' "$EXPORT" | jget '["delivery"]["status"]')
        if [ "$DELIVERY_STATUS" = "delivered" ]; then
            break
        fi
        sleep 1
    done
fi

if [ "$DELIVERY_STATUS" != "delivered" ]; then
    echo "smoke_test.sh: export $EXPORT_ID was not delivered" >&2
    exit 1
fi

echo "[5/6] verify export file"
curl -fsS --max-time 30 "$BASE/api/exports/$EXPORT_ID/file" >/dev/null

echo "[6/6] verify delivery receipt"
RECEIPT_ID=$(printf '%s' "$EXPORT" | jget '["delivery"]["receipt"]["delivery_id"]')
IDEMPOTENCY_KEY=$(printf '%s' "$EXPORT" | jget '["idempotency_key"]')
FINAL_BATCH=$(curl -fsS --max-time 10 "$BASE/api/batches/$BATCH_ID")
echo "case_counts: $(printf '%s' "$FINAL_BATCH" | jget '["case_counts"]')"
echo "export=$EXPORT_ID delivery=$DELIVERY_STATUS receipt=$RECEIPT_ID key=$IDEMPOTENCY_KEY"
echo "smoke test passed"
