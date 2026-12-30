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

ACTION="${1:-all}"
case "${ACTION}" in
  buggy|fixed)
    "${TMP_DIR}/lab19" -mode="${ACTION}"
    ;;
  all)
    echo "=== Lab 19 — MODE=buggy (SIGTERM immediate exit, no preStop, async Endpoint lag=300ms) ==="
    "${TMP_DIR}/lab19" -mode=buggy
    echo ""
    echo "=== Lab 19 — MODE=fixed (preStop=450ms > sync lag + http.Server.Shutdown drain) ==="
    "${TMP_DIR}/lab19" -mode=fixed
    ;;
  *)
    echo "Usage: $0 [all|buggy|fixed]" >&2
    exit 2
    ;;
esac
