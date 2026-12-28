#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if [[ "${1:-}" == "clean" ]]; then
  if command -v docker >/dev/null 2>&1; then
    docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  echo "[clean] Lab 10 MySQL container and volume removed."
  exit 0
fi

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is required for Lab 10 (MySQL 8.4 Undo History List)." >&2
  exit 1
fi

cleanup() {
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[1/3] Starting MySQL 8.4 container ..."
docker compose -f "${COMPOSE_FILE}" up -d --wait

echo "[2/3] Reproducing long-lived REPEATABLE READ snapshot + UPDATE churn + purge recovery ..."
TMP_JSON="$(mktemp)"
trap 'rm -f "${TMP_JSON}"; cleanup' EXIT
python3 "${LAB_DIR}/load.py" --batches "${LAB10_BATCHES:-35}" | tee "${TMP_JSON}"

echo ""
echo "[3/3] Lab 10 Summary (DBG-10: Before vs Inflated vs After COMMIT)"
python3 - "${TMP_JSON}" <<'PY'
import json, sys

d = json.loads(open(sys.argv[1], encoding="utf-8").read())
print(f"Baseline  History List : {d['baseline_history_list']:>10d}  | query median: {d['baseline_query_ms']:.2f} ms")
print(f"Inflated  History List : {d['inflated_history_list']:>10d}  | query median: {d['degraded_query_ms']:.2f} ms")
print(f"Recovered History List : {d['recovered_history_list']:>10d}  | query median: {d['recovered_query_ms']:.2f} ms")
PY
