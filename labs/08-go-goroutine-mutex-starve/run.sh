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
  echo "[ERROR] go toolchain not found on PATH. Install Go 1.22+ to run Lab 08." >&2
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
  echo "[ERROR] server did not become ready at ${url}" >&2
  return 1
}

run_phase() {
  local mode="$1"
  local base_url="http://127.0.0.1:${PORT}"

  echo ""
  echo "================================================================"
  echo " Lab 08 (DBG-08) — Phase: MODE=${mode}"
  echo "================================================================"

  MODE="${mode}" "${TMP_DIR}/lab08" -role=server -addr="127.0.0.1:${PORT}" -mode="${mode}" \
    >"${TMP_DIR}/${mode}.server.log" 2>&1 &
  SERVER_PID=$!
  wait_ready "${base_url}"

  echo "[1/3] Driving ${REQUESTS} requests (concurrency=${CONCURRENCY}) against ${base_url}/work ..."
  "${TMP_DIR}/lab08" -role=load -target="${base_url}/work" \
    -requests="${REQUESTS}" -concurrency="${CONCURRENCY}" \
    | tee "${TMP_DIR}/${mode}.load.json"

  echo ""
  echo "[2/3] Forensic snapshot: GET ${base_url}/stats"
  curl -fsS "${base_url}/stats" | python3 -m json.tool | tee "${TMP_DIR}/${mode}.stats.json"

  echo ""
  echo "[3/3] Forensic snapshot: top stacks from /debug/pprof/goroutine?debug=1"
  curl -fsS "${base_url}/debug/pprof/goroutine?debug=1" | head -n 22

  if [[ "${mode}" == "buggy" ]]; then
    echo ""
    echo "[Bonus] Top mutex contention stack from /debug/pprof/mutex?debug=1"
    curl -fsS "${base_url}/debug/pprof/mutex?debug=1" | head -n 16
  fi

  kill "${SERVER_PID}" 2>/dev/null || true
  wait "${SERVER_PID}" 2>/dev/null || true
  SERVER_PID=""
}

echo "[build] Compiling pure-Go Lab 08 binary with ${GO_BIN} ..."
(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab08" .)

ACTION="${1:-all}"
case "${ACTION}" in
  buggy)
    run_phase "buggy"
    ;;
  fixed)
    run_phase "fixed"
    ;;
  all)
    run_phase "buggy"
    run_phase "fixed"
    echo ""
    echo "================================================================"
    echo " Lab 08 Summary (Buggy vs Fixed)"
    echo "================================================================"
    python3 - "${TMP_DIR}/buggy.load.json" "${TMP_DIR}/buggy.stats.json" \
              "${TMP_DIR}/fixed.load.json" "${TMP_DIR}/fixed.stats.json" <<'PY'
import json, sys

bl, bs, fl, fs = [json.loads(open(p, encoding="utf-8").read()) for p in sys.argv[1:5]]
print(f"{'Metric':<28} {'MODE=buggy':>16} {'MODE=fixed':>16}")
print("-" * 62)
print(f"{'Request P50 (ms)':<28} {bl['p50_ms']:>16.2f} {fl['p50_ms']:>16.2f}")
print(f"{'Request P99 (ms)':<28} {bl['p99_ms']:>16.2f} {fl['p99_ms']:>16.2f}")
print(f"{'Request P999 (ms)':<28} {bl['p999_ms']:>16.2f} {fl['p999_ms']:>16.2f}")
print(f"{'Mutex Wait P99 (ms)':<28} {bs['mutex_wait_p99_ms']:>16.2f} {fs['mutex_wait_p99_ms']:>16.2f}")
print(f"{'Goroutines After Load':<28} {bs['goroutines']:>16d} {fs['goroutines']:>16d}")
print(f"{'Leaked Goroutines':<28} {bs['leaked_goroutines']:>16d} {fs['leaked_goroutines']:>16d}")
print(f"{'Heap Alloc (MiB)':<28} {bs['heap_alloc_bytes']/1048576:>16.2f} {fs['heap_alloc_bytes']/1048576:>16.2f}")
PY
    ;;
  *)
    echo "Usage: $0 [all|buggy|fixed]" >&2
    exit 2
    ;;
esac
