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

(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab20" .)

"${TMP_DIR}/lab20" -mode=buggy >"${TMP_DIR}/buggy.json"
"${TMP_DIR}/lab20" -mode=fixed >"${TMP_DIR}/fixed.json"

python3 - "${TMP_DIR}/buggy.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

b = json.loads(open(sys.argv[1], encoding="utf-8").read())
f = json.loads(open(sys.argv[2], encoding="utf-8").read())

errors = []
if b["pre_trigger"]["success_rate_pct"] < 90.0:
    errors.append(f"buggy pre_trigger should be healthy (>=90%), got {b['pre_trigger']['success_rate_pct']:.1f}%")
if b["post_recovery"]["success_rate_pct"] > 35.0:
    errors.append(
        f"expected metastable collapse after trigger cleared in buggy mode (<=35%), got {b['post_recovery']['success_rate_pct']:.1f}%"
    )
if b["post_recovery"]["retry_amplification"] < 2.2:
    errors.append(
        f"expected retry storm amplification >=2.2x in buggy recovery, got {b['post_recovery']['retry_amplification']:.2f}x"
    )
if f["post_recovery"]["success_rate_pct"] < 95.0:
    errors.append(
        f"expected rapid recovery >=95% in fixed mode, got {f['post_recovery']['success_rate_pct']:.1f}%"
    )
if f["post_recovery"]["retry_amplification"] > 1.2:
    errors.append(
        f"expected bounded retry amplification <=1.2x in fixed recovery, got {f['post_recovery']['retry_amplification']:.2f}x"
    )

print(
    f"buggy: pre={b['pre_trigger']['success_rate_pct']:.1f}% "
    f"post_recovery={b['post_recovery']['success_rate_pct']:.1f}% "
    f"amp={b['post_recovery']['retry_amplification']:.2f}x wasted={b['backend_wasted_expired_work']}"
)
print(
    f"fixed: pre={f['pre_trigger']['success_rate_pct']:.1f}% "
    f"post_recovery={f['post_recovery']['success_rate_pct']:.1f}% "
    f"amp={f['post_recovery']['retry_amplification']:.2f}x shed503={f['backend_fast_shed_503']}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print(
    f"[PASS] Lab 20 verified: post-trigger recovery {b['post_recovery']['success_rate_pct']:.1f}% -> "
    f"{f['post_recovery']['success_rate_pct']:.1f}%"
)
PY
