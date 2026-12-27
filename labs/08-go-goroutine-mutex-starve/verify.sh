#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${LAB08_PORT:-18088}"
REQUESTS="${LAB08_REQUESTS:-320}"
CONCURRENCY="${LAB08_CONCURRENCY:-32}"
GO_BIN="${GO_BIN:-$(command -v go || true)}"

if [[ -z "${GO_BIN}" && -x /opt/homebrew/bin/go ]]; then
  GO_BIN="/opt/homebrew/bin/go"
fi
if [[ -z "${GO_BIN}" ]]; then
  echo "[ERROR] go toolchain not found on PATH." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
SERVER_PID=""
cleanup() {
  if [[ -n "${SERVER_PID}" ]]; then
    kill "${SERVER_PID}" 2>/dev/null || true
    wait "${SERVER_PID}" 2>/dev/null || true
    SERVER_PID=""
  fi
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

wait_ready() {
  local url="$1"
  for _ in $(seq 1 50); do
    if curl -fsS "${url}/healthz" >/dev/null 2>&1; then
      return 0
    fi
    sleep 0.1
  done
  echo "[ERROR] server did not start on ${url}" >&2
  return 1
}

(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab08" .)

for mode in buggy fixed; do
  base_url="http://127.0.0.1:${PORT}"
  MODE="${mode}" "${TMP_DIR}/lab08" -role=server -addr="127.0.0.1:${PORT}" -mode="${mode}" \
    >"${TMP_DIR}/${mode}.log" 2>&1 &
  SERVER_PID=$!
  wait_ready "${base_url}"

  "${TMP_DIR}/lab08" -role=load -target="${base_url}/work" \
    -requests="${REQUESTS}" -concurrency="${CONCURRENCY}" \
    >"${TMP_DIR}/${mode}.load.json"
  curl -fsS "${base_url}/stats" >"${TMP_DIR}/${mode}.stats.json"
  curl -fsS "${base_url}/debug/pprof/goroutine?debug=1" >"${TMP_DIR}/${mode}.pprof.txt"
  curl -fsS "${base_url}/debug/pprof/mutex?debug=1" >"${TMP_DIR}/${mode}.mutex.txt"

  kill "${SERVER_PID}" 2>/dev/null || true
  wait "${SERVER_PID}" 2>/dev/null || true
  SERVER_PID=""
done

python3 - "${TMP_DIR}/buggy.load.json" "${TMP_DIR}/buggy.stats.json" \
          "${TMP_DIR}/fixed.load.json" "${TMP_DIR}/fixed.stats.json" \
          "${TMP_DIR}/buggy.pprof.txt" "${TMP_DIR}/buggy.mutex.txt" <<'PY'
import json, sys

bl = json.loads(open(sys.argv[1], encoding="utf-8").read())
bs = json.loads(open(sys.argv[2], encoding="utf-8").read())
fl = json.loads(open(sys.argv[3], encoding="utf-8").read())
fs = json.loads(open(sys.argv[4], encoding="utf-8").read())
pprof_txt = open(sys.argv[5], encoding="utf-8").read()
mutex_txt = open(sys.argv[6], encoding="utf-8").read()

errors = []
if bl["errors"] != 0 or fl["errors"] != 0:
    errors.append(f"unexpected HTTP errors: buggy={bl['errors']} fixed={fl['errors']}")
if bs["goroutines"] < fs["goroutines"] + 1000:
    errors.append(
        f"expected massive goroutine leak in buggy mode: buggy={bs['goroutines']} fixed={fs['goroutines']}"
    )
if fs["leaked_goroutines"] != 0:
    errors.append(f"expected 0 leaked goroutines in fixed mode, got {fs['leaked_goroutines']}")
if bs["mutex_wait_p99_ms"] < 10.0:
    errors.append(
        f"expected buggy mutex_wait_p99_ms >= 10ms (starvation threshold is 1ms), got {bs['mutex_wait_p99_ms']:.2f}"
    )
if bl["p99_ms"] < max(fl["p99_ms"] * 5.0, 40.0):
    errors.append(
        f"expected >=5x P99 cliff in buggy mode: buggy={bl['p99_ms']:.2f}ms fixed={fl['p99_ms']:.2f}ms"
    )
if bl["p50_ms"] < fl["p50_ms"] * 10.0:
    errors.append(
        f"expected >=10x P50 cliff in buggy mode: buggy={bl['p50_ms']:.2f}ms fixed={fl['p50_ms']:.2f}ms"
    )
if "handleWork.func1" not in pprof_txt:
    errors.append("expected 'handleWork.func1' leaked goroutine stack in /debug/pprof/goroutine?debug=1")
if "handleWork" not in mutex_txt:
    errors.append("expected 'handleWork' contention stack in /debug/pprof/mutex?debug=1")

print(
    f"buggy: p50={bl['p50_ms']:.2f}ms p99={bl['p99_ms']:.2f}ms p999={bl['p999_ms']:.2f}ms "
    f"mutex_wait_p99={bs['mutex_wait_p99_ms']:.2f}ms goroutines={bs['goroutines']} "
    f"heap_mib={bs['heap_alloc_bytes']/1048576:.2f}"
)
print(
    f"fixed: p50={fl['p50_ms']:.2f}ms p99={fl['p99_ms']:.2f}ms p999={fl['p999_ms']:.2f}ms "
    f"mutex_wait_p99={fs['mutex_wait_p99_ms']:.2f}ms goroutines={fs['goroutines']} "
    f"heap_mib={fs['heap_alloc_bytes']/1048576:.2f}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

ratio = bl["p99_ms"] / max(fl["p99_ms"], 0.01)
print(f"[PASS] Lab 08 verified: P99 reduced {ratio:.1f}x, leaked goroutines {bs['goroutines']} -> {fs['goroutines']}")
PY
