#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GO_BIN="${GO_BIN:-$(command -v go || true)}"

if [[ -z "${GO_BIN}" && -x /opt/homebrew/bin/go ]]; then
  GO_BIN="/opt/homebrew/bin/go"
fi
if [[ -z "${GO_BIN}" ]]; then
  echo "[ERROR] go toolchain not found on PATH. Install Go 1.22+ to run Lab 09." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

echo "[build] Compiling pure-Go stdlib HTTP/2 Lab 09 binary with ${GO_BIN} ..."
(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab09" .)

MODE_ARG="${1:-all}"
echo "[run] Running HTTP/2 zombie-connection & HOL scenario (mode=${MODE_ARG}) ..."
"${TMP_DIR}/lab09" -mode="${MODE_ARG}" | tee "${TMP_DIR}/result.json"

if [[ "${MODE_ARG}" == "all" ]]; then
  echo ""
  echo "================================================================"
  echo " Lab 09 Summary (DBG-09: Buggy vs Fixed)"
  echo "================================================================"
  python3 - "${TMP_DIR}/result.json" <<'PY'
import json, sys

buggy, fixed = json.loads(open(sys.argv[1], encoding="utf-8").read())
b_base = f"{buggy['baseline_ok']}/{buggy['baseline_total']}"
f_base = f"{fixed['baseline_ok']}/{fixed['baseline_total']}"
b_probe = f"{buggy['direct_probe_ok']}/{buggy['direct_probe_total']}"
f_probe = f"{fixed['direct_probe_ok']}/{fixed['direct_probe_total']}"
b_later = f"{buggy['post_recovery_later_ok']}/18"
f_later = f"{fixed['post_recovery_later_ok']}/18"
print(f"{'Metric':<34} {'MODE=buggy':>14} {'MODE=fixed':>14}")
print("-" * 64)
print(f"{'Negotiated Protocol':<34} {buggy['http_proto']:>14} {fixed['http_proto']:>14}")
print(f"{'Baseline OK':<34} {b_base:>14} {f_base:>14}")
print(f"{'Direct Probe OK (healthy backend)':<34} {b_probe:>14} {f_probe:>14}")
print(f"{'Direct Probe P99 (ms)':<34} {buggy['direct_probe_p99_ms']:>14.2f} {fixed['direct_probe_p99_ms']:>14.2f}")
print(f"{'Post-Recovery Waves 2-4 OK':<34} {b_later:>14} {f_later:>14}")
print(f"{'Post-Recovery Waves 2-4 504 Fail':<34} {buggy['post_recovery_later_fail']:>14d} {fixed['post_recovery_later_fail']:>14d}")
print(f"{'Post-Recovery Waves 2-4 P99 (ms)':<34} {buggy['post_recovery_later_p99_ms']:>14.2f} {fixed['post_recovery_later_p99_ms']:>14.2f}")
print(f"{'Upstream TCP Dials (Conn Evicted)':<34} {buggy['upstream_tcp_dials']:>14d} {fixed['upstream_tcp_dials']:>14d}")
print(f"{'Stuck on Zombie H2 Conn':<34} {str(buggy['zombie_conn_stuck']):>14} {str(fixed['zombie_conn_stuck']):>14}")
PY
fi
