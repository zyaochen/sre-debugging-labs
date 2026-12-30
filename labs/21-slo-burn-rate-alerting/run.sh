#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ACTION="${1:-all}"

case "${ACTION}" in
  buggy|fixed)
    python3 "${LAB_DIR}/simulate.py" --mode="${ACTION}"
    ;;
  all)
    echo "=== Lab 21 — MODE=buggy (Static 1m error_rate > 0.3% Page Alert) ==="
    python3 "${LAB_DIR}/simulate.py" --mode=buggy
    echo ""
    echo "=== Lab 21 — MODE=fixed (Multi-window Multi-burn-rate: 14.4x / 6x Page, 3x Ticket) ==="
    python3 "${LAB_DIR}/simulate.py" --mode=fixed
    ;;
  *)
    echo "Usage: $0 [all|buggy|fixed]" >&2
    exit 2
    ;;
esac
