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
cleanup() { rm -rf "${TMP_DIR}"; }
trap cleanup EXIT

(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab06" .)

"${TMP_DIR}/lab06" -mode=buggy >"${TMP_DIR}/buggy.json"
"${TMP_DIR}/lab06" -mode=fixed >"${TMP_DIR}/fixed.json"

python3 - "${TMP_DIR}/buggy.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

b = json.loads(open(sys.argv[1], encoding="utf-8").read())
f = json.loads(open(sys.argv[2], encoding="utf-8").read())

errors = []
if b["queries_per_lookup"] < 6.0:
    errors.append(f"expected >=6x DNS amplification in buggy mode, got {b['queries_per_lookup']:.2f}x")
if b["nxdomain_responses"] < 500:
    errors.append(f"expected massive NXDOMAIN storm in buggy mode, got {b['nxdomain_responses']}")
if b["dns_timeouts"] < 5:
    errors.append(f"expected UDP race timeouts in buggy mode, got {b['dns_timeouts']}")
if f["dns_timeouts"] != 0:
    errors.append(f"expected 0 DNS timeouts in fixed mode, got {f['dns_timeouts']}")
if f["nxdomain_responses"] != 0:
    errors.append(f"expected 0 NXDOMAIN in fixed mode, got {f['nxdomain_responses']}")
if f["udp_queries_total"] > b["udp_queries_total"] / 20:
    errors.append(
        f"expected >=20x query reduction in fixed mode: buggy={b['udp_queries_total']} fixed={f['udp_queries_total']}"
    )
if b["p99_ms"] < max(f["p99_ms"] * 10.0, 80.0):
    errors.append(f"expected >=10x P99 reduction: buggy={b['p99_ms']:.2f}ms fixed={f['p99_ms']:.2f}ms")

print(
    f"buggy: queries={b['udp_queries_total']} ({b['queries_per_lookup']:.1f}x) "
    f"nxdomain={b['nxdomain_responses']} drops={b['conntrack_race_drops']} "
    f"timeouts={b['dns_timeouts']} p99={b['p99_ms']:.2f}ms"
)
print(
    f"fixed: queries={f['udp_queries_total']} ({f['queries_per_lookup']:.2f}x) "
    f"nxdomain={f['nxdomain_responses']} drops={f['conntrack_race_drops']} "
    f"timeouts={f['dns_timeouts']} p99={f['p99_ms']:.2f}ms"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print(f"[PASS] Lab 06 verified: UDP queries {b['udp_queries_total']} -> {f['udp_queries_total']}, timeouts {b['dns_timeouts']} -> 0")
PY
