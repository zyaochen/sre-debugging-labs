#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="${LAB_DIR}/docker-compose.yml"

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker on a Linux kernel is required to verify Lab 04." >&2
  exit 1
fi

if [[ "${ALLOW_CONNTRACK_TUNE:-0}" != "1" ]]; then
  echo "[ERROR] Set ALLOW_CONNTRACK_TUNE=1 inside a disposable Linux VM to run Lab 04 verification." >&2
  exit 1
fi

TMP_LOG="$(mktemp)"
cleanup() {
  rm -f "${TMP_LOG}"
  docker compose -f "${COMPOSE_FILE}" down -v --remove-orphans >/dev/null 2>&1 || true
}
trap cleanup EXIT

ALLOW_CONNTRACK_TUNE=1 docker compose -f "${COMPOSE_FILE}" up --build --abort-on-container-exit \
  | tee "${TMP_LOG}"

python3 - "${TMP_LOG}" <<'PY'
import json, re, sys

text = open(sys.argv[1], encoding="utf-8").read()
blocks = re.findall(r"\{\s*\"target\":.*?\}", text, flags=re.DOTALL)
if len(blocks) < 2:
    print("[FAIL] expected two JSON load reports (throttled vs restored) in Lab 04 output", file=sys.stderr)
    sys.exit(1)

buggy = json.loads(blocks[0])
fixed = json.loads(blocks[1])
errors = []
if buggy["timeouts"] + buggy["other_errors"] == 0:
    errors.append("expected SYN drop / connection failures when nf_conntrack_max was tight")
if fixed["succeeded"] <= buggy["succeeded"]:
    errors.append(
        f"expected restored nf_conntrack_max to recover connections: buggy={buggy['succeeded']} fixed={fixed['succeeded']}"
    )

print(f"tight   conntrack: succeeded={buggy['succeeded']}/{buggy['attempted']} timeouts={buggy['timeouts']}")
print(f"restored conntrack: succeeded={fixed['succeeded']}/{fixed['attempted']} timeouts={fixed['timeouts']}")

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)
print("[PASS] Lab 04 verified: nf_conntrack exhaustion reproduced and recovered after sysctl restoration")
PY
