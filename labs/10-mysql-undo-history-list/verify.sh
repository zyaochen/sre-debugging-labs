#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is required to verify Lab 10." >&2
  exit 1
fi

TMP_JSON="$(mktemp)"
cleanup() {
  rm -f "${TMP_JSON}"
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose -f "${COMPOSE_FILE}" up -d --wait >/dev/null
python3 "${LAB_DIR}/load.py" --batches "${LAB10_BATCHES:-35}" >"${TMP_JSON}"

python3 - "${TMP_JSON}" <<'PY'
import json, sys

d = json.loads(open(sys.argv[1], encoding="utf-8").read())
errors = []
if d["inflated_history_list"] <= d["baseline_history_list"] + 15:
    errors.append(
        f"expected History list length to climb under open snapshot: "
        f"baseline={d['baseline_history_list']} inflated={d['inflated_history_list']}"
    )
if d["recovered_history_list"] >= d["inflated_history_list"]:
    errors.append(
        f"expected History list length to drain after COMMIT: "
        f"inflated={d['inflated_history_list']} recovered={d['recovered_history_list']}"
    )
if "trx_id" not in d["active_trx_during_incident"]:
    errors.append("expected open snapshot row in information_schema.innodb_trx")

print(
    f"history_list: baseline={d['baseline_history_list']} -> inflated={d['inflated_history_list']} "
    f"-> recovered={d['recovered_history_list']} | "
    f"query_ms: {d['baseline_query_ms']} -> {d['degraded_query_ms']} -> {d['recovered_query_ms']}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print("[PASS] Lab 10 verified: InnoDB History list length inflated under idle snapshot and drained after COMMIT")
PY
