#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if [[ "${1:-}" == "clean" ]]; then
  if command -v docker >/dev/null 2>&1; then
    docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
  fi
  echo "[clean] Lab 04 resources cleaned."
  exit 0
fi

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker on a Linux kernel (or Linux VM) is required for Lab 04." >&2
  exit 1
fi

if [[ "${ALLOW_CONNTRACK_TUNE:-0}" != "1" ]]; then
  echo "[WARN] Lab 04 temporarily lowers net.netfilter.nf_conntrack_max inside a privileged Linux container" >&2
  echo "       (restored automatically on exit). Run inside a disposable Linux VM with:" >&2
  echo "         ALLOW_CONNTRACK_TUNE=1 bash labs/04-conntrack-table-full/run.sh" >&2
  exit 1
fi

cleanup() {
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

ALLOW_CONNTRACK_TUNE=1 docker compose -f "${COMPOSE_FILE}" up --build --abort-on-container-exit
