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

ACTION="${1:-all}"
case "${ACTION}" in
  buggy|fixed)
    "${TMP_DIR}/lab20" -mode="${ACTION}"
    ;;
  all)
    echo "=== Lab 20 — MODE=buggy (Unbounded FIFO + 3x unbudgeted retries -> Metastable lock-in) ==="
    "${TMP_DIR}/lab20" -mode=buggy
    echo ""
    echo "=== Lab 20 — MODE=fixed (10% Retry Budget + Deadline-aware Fast Load Shedding) ==="
    "${TMP_DIR}/lab20" -mode=fixed
    ;;
  *)
    echo "Usage: $0 [all|buggy|fixed]" >&2
    exit 2
    ;;
esac
