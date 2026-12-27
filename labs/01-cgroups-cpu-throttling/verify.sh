#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is required to verify Lab 01." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker compose -f "${COMPOSE_FILE}" up -d --build >/dev/null

for port in 18081 18082; do
  for _ in $(seq 1 40); do
    if curl -fsS "http://127.0.0.1:${port}/healthz" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
done

python3 "${LAB_DIR}/loadgen.py" --url "http://127.0.0.1:18081" --requests 32 --concurrency 4 >"${TMP_DIR}/throttled.json"
python3 "${LAB_DIR}/loadgen.py" --url "http://127.0.0.1:18082" --requests 32 --concurrency 4 >"${TMP_DIR}/fixed.json"

python3 - "${TMP_DIR}/throttled.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

t = json.loads(open(sys.argv[1], encoding="utf-8").read())
f = json.loads(open(sys.argv[2], encoding="utf-8").read())

errors = []
if t["delta_nr_throttled"] <= 0:
    errors.append(f"expected nr_throttled > 0 under cpus=0.20, got {t['delta_nr_throttled']}")
if t["p99_ms"] < max(f["p99_ms"] * 2.5, 80.0):
    errors.append(f"expected >=2.5x P99 spike under throttling: throttled={t['p99_ms']}ms fixed={f['p99_ms']}ms")
if f["delta_nr_throttled"] > t["delta_nr_throttled"]:
    errors.append("fixed worker had more throttled periods than constrained worker")

print(
    f"throttled (cpus=0.20): p50={t['p50_ms']}ms p99={t['p99_ms']}ms "
    f"nr_throttled=+{t['delta_nr_throttled']} throttled_usec=+{t['delta_throttled_usec']}"
)
print(
    f"fixed     (cpus=2.00): p50={f['p50_ms']}ms p99={f['p99_ms']}ms "
    f"nr_throttled=+{f['delta_nr_throttled']} throttled_usec=+{f['delta_throttled_usec']}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

ratio = t["p99_ms"] / max(f["p99_ms"], 0.1)
print(f"[PASS] Lab 01 verified: cgroups throttling inflated P99 by {ratio:.1f}x")
PY
