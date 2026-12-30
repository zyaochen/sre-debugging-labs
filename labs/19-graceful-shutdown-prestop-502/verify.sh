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

(cd "${LAB_DIR}" && "${GO_BIN}" build -o "${TMP_DIR}/lab19" .)

"${TMP_DIR}/lab19" -mode=buggy >"${TMP_DIR}/buggy.json"
"${TMP_DIR}/lab19" -mode=fixed >"${TMP_DIR}/fixed.json"

python3 - "${TMP_DIR}/buggy.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

b = json.loads(open(sys.argv[1], encoding="utf-8").read())
f = json.loads(open(sys.argv[2], encoding="utf-8").read())

errors = []
if b["bad_gateway_502"] < 20:
    errors.append(f"expected >=20 502 Bad Gateway in buggy mode, got {b['bad_gateway_502']}")
if f["bad_gateway_502"] != 0:
    errors.append(f"expected 0 502 Bad Gateway in fixed mode, got {f['bad_gateway_502']}")
if f["client_errors"] != 0:
    errors.append(f"expected 0 client errors in fixed mode, got {f['client_errors']}")
if f["ok_200"] < 100:
    errors.append(f"expected >=100 successful requests in fixed mode, got {f['ok_200']}")

print(
    f"buggy: total={b['total_requests']} ok_200={b['ok_200']} "
    f"502={b['bad_gateway_502']} err_rate={b['error_rate_pct']:.2f}%"
)
print(
    f"fixed: total={f['total_requests']} ok_200={f['ok_200']} "
    f"502={f['bad_gateway_502']} err_rate={f['error_rate_pct']:.2f}%"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print(f"[PASS] Lab 19 verified: rolling-update 502 errors {b['bad_gateway_502']} -> 0")
PY
