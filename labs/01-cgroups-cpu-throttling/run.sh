#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is required for Lab 01 (cgroups v2 CPU throttling)." >&2
  exit 1
fi

cleanup() {
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}

ACTION="${1:-all}"
if [[ "${ACTION}" == "clean" ]]; then
  cleanup
  echo "[clean] Lab 01 containers removed."
  exit 0
fi

trap cleanup EXIT

wait_ready() {
  local url="$1"
  for _ in $(seq 1 40); do
    if curl -fsS "${url}/healthz" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.25
  done
  echo "[ERROR] timed out waiting for ${url}/healthz" >&2
  return 1
}

echo "[1/4] Starting cgroups-constrained worker (cpus=0.20) and fixed worker (cpus=2.00) ..."
docker compose -f "${COMPOSE_FILE}" up -d --build
wait_ready "http://127.0.0.1:18081"
wait_ready "http://127.0.0.1:18082"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"; cleanup' EXIT

echo ""
echo "[2/4] Reproducing CFS throttling on worker-throttled (cpus: 0.20, 4 burst threads) ..."
python3 "${LAB_DIR}/loadgen.py" --url "http://127.0.0.1:18081" --requests 32 --concurrency 4 \
  | tee "${TMP_DIR}/throttled.json"

echo ""
echo "[3/4] Forensic snapshot inside worker-throttled (/sys/fs/cgroup/cpu.max & cpu.stat):"
docker compose -f "${COMPOSE_FILE}" exec -T worker-throttled sh -c \
  'echo "cpu.max: $(cat /sys/fs/cgroup/cpu.max 2>/dev/null || echo n/a)"; cat /sys/fs/cgroup/cpu.stat 2>/dev/null || cat /sys/fs/cgroup/cpu/cpu.stat'
docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' \
  $(docker compose -f "${COMPOSE_FILE}" ps -q)

echo ""
echo "[4/4] Verifying fix on worker-fixed (cpus: 2.00, identical workload) ..."
python3 "${LAB_DIR}/loadgen.py" --url "http://127.0.0.1:18082" --requests 32 --concurrency 4 \
  | tee "${TMP_DIR}/fixed.json"

echo ""
echo "================================================================"
echo " Lab 01 Summary (DBG-01: Throttled 0.20 CPU vs Fixed 2.00 CPU)"
echo "================================================================"
python3 - "${TMP_DIR}/throttled.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

t, f = [json.loads(open(p, encoding="utf-8").read()) for p in sys.argv[1:3]]
print(f"{'Metric':<30} {'cpus=0.20':>16} {'cpus=2.00':>16}")
print("-" * 64)
print(f"{'cpu.max':<30} {t['cpu_max']:>16} {f['cpu_max']:>16}")
print(f"{'Request P50 (ms)':<30} {t['p50_ms']:>16.2f} {f['p50_ms']:>16.2f}")
print(f"{'Request P99 (ms)':<30} {t['p99_ms']:>16.2f} {f['p99_ms']:>16.2f}")
print(f"{'Delta nr_throttled':<30} {t['delta_nr_throttled']:>16d} {f['delta_nr_throttled']:>16d}")
print(f"{'Delta throttled_usec':<30} {t['delta_throttled_usec']:>16d} {f['delta_throttled_usec']:>16d}")
print(f"{'Throttled Period Ratio':<30} {t['delta_throttled_ratio']:>16.2%} {f['delta_throttled_ratio']:>16.2%}")
PY
