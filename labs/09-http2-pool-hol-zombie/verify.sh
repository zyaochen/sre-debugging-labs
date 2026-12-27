#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GO_BIN="${GO_BIN:-$(command -v go || true)}"

if [[ -z "${GO_BIN}" && -x /opt/homebrew/bin/go ]]; then
  GO_BIN="/opt/homebrew/bin/go"
fi
if [[ -z "${GO_BIN}" ]]; then
  echo "[ERROR] go toolchain not found on PATH." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab09" .)
"${TMP_DIR}/lab09" -mode=all >"${TMP_DIR}/result.json"

python3 - "${TMP_DIR}/result.json" <<'PY'
import json, sys

buggy, fixed = json.loads(open(sys.argv[1], encoding="utf-8").read())
errors = []

for label, row in (("buggy", buggy), ("fixed", fixed)):
    if row["http_proto"] != "HTTP/2.0":
        errors.append(f"{label}: expected HTTP/2.0, got {row['http_proto']!r}")
    if row["baseline_ok"] != row["baseline_total"]:
        errors.append(f"{label}: baseline failed ({row['baseline_ok']}/{row['baseline_total']})")
    if row["direct_probe_ok"] != row["direct_probe_total"]:
        errors.append(f"{label}: direct probe failed ({row['direct_probe_ok']}/{row['direct_probe_total']})")

if buggy["post_recovery_later_fail"] < 18 or not buggy["zombie_conn_stuck"]:
    errors.append(
        f"buggy: expected 18/18 stuck 504 on zombie H2 conn (dials={buggy['upstream_tcp_dials']}, fail={buggy['post_recovery_later_fail']})"
    )
if fixed["post_recovery_later_ok"] != 18 or fixed["post_recovery_later_fail"] != 0:
    errors.append(
        f"fixed: expected 18/18 recovery after H2 ping eviction, got ok={fixed['post_recovery_later_ok']} fail={fixed['post_recovery_later_fail']}"
    )
if fixed["upstream_tcp_dials"] < 2:
    errors.append(f"fixed: expected fresh TCP dial (>=2), got {fixed['upstream_tcp_dials']}")

print(
    f"buggy: proto={buggy['http_proto']} direct_probe={buggy['direct_probe_ok']}/{buggy['direct_probe_total']} "
    f"({buggy['direct_probe_p99_ms']:.2f}ms) post_recovery_ok={buggy['post_recovery_later_ok']}/18 "
    f"post_recovery_fail={buggy['post_recovery_later_fail']}/18 tcp_dials={buggy['upstream_tcp_dials']} stuck={buggy['zombie_conn_stuck']}"
)
print(
    f"fixed: proto={fixed['http_proto']} direct_probe={fixed['direct_probe_ok']}/{fixed['direct_probe_total']} "
    f"({fixed['direct_probe_p99_ms']:.2f}ms) post_recovery_ok={fixed['post_recovery_later_ok']}/18 "
    f"post_recovery_fail={fixed['post_recovery_later_fail']}/18 p99={fixed['post_recovery_later_p99_ms']:.2f}ms "
    f"tcp_dials={fixed['upstream_tcp_dials']} stuck={fixed['zombie_conn_stuck']}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print("[PASS] Lab 09 verified: HTTP/2 zombie connection reproduced (0/18 ok -> 18/18 ok after PING+deadline fix)")
PY
