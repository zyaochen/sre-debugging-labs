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

ACTION="${1:-all}"
case "${ACTION}" in
  buggy|fixed)
    "${TMP_DIR}/lab06" -mode="${ACTION}"
    ;;
  all)
    echo "=== Lab 06 (DBG-06) — MODE=buggy (ndots:5 + 4 search domains + A/AAAA, no local cache) ==="
    "${TMP_DIR}/lab06" -mode=buggy | tee "${TMP_DIR}/buggy.json"
    echo ""
    echo "=== Lab 06 (DBG-06) — MODE=fixed (ndots:2 + FQDN trailing dot + local DNS cache) ==="
    "${TMP_DIR}/lab06" -mode=fixed | tee "${TMP_DIR}/fixed.json"
    ;;
  *)
    echo "Usage: $0 [all|buggy|fixed]" >&2
    exit 2
    ;;
esac
