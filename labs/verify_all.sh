#!/usr/bin/env bash
set -Eeuo pipefail

LABS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MODE="${1:---local-only}"
case "${MODE}" in
  --local-only|--all)
    ;;
  -h|--help)
    echo "Usage: $0 [--local-only | --all]"
    echo "  --local-only  Run zero-Docker local labs (06, 08, 09, 19, 20, 21). Suitable for macOS/Linux/CI."
    echo "  --all         Run all labs whose runtime prerequisites (Docker/Linux/kind) are present."
    exit 0
    ;;
  *)
    echo "Unknown option: ${MODE}. Use --local-only or --all." >&2
    exit 2
    ;;
esac

PASS_COUNT=0
SKIP_COUNT=0
FAIL_COUNT=0

run_lab() {
  local name="$1"
  local script="${LABS_DIR}/${name}/verify.sh"
  echo ""
  echo ">>> Running ${name}/verify.sh ..."
  if bash "${script}"; then
    PASS_COUNT=$((PASS_COUNT + 1))
  else
    echo "[FAIL] ${name}/verify.sh failed" >&2
    FAIL_COUNT=$((FAIL_COUNT + 1))
  fi
}

skip_lab() {
  local name="$1"
  local reason="$2"
  echo ""
  echo ">>> [SKIP] ${name}: ${reason}"
  SKIP_COUNT=$((SKIP_COUNT + 1))
}

has_docker() {
  command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

# Always run zero-Docker local labs (06, 08, 09, 19, 20, 21)
run_lab "06-dns-ndots-amplification"
run_lab "08-go-goroutine-mutex-starve"
run_lab "09-http2-pool-hol-zombie"
run_lab "19-graceful-shutdown-prestop-502"
run_lab "20-retry-storm-metastable"
run_lab "21-slo-burn-rate-alerting"

if [[ "${MODE}" == "--all" ]]; then
  if has_docker; then
    run_lab "01-cgroups-cpu-throttling"
    run_lab "10-mysql-undo-history-list"
  else
    skip_lab "01-cgroups-cpu-throttling" "Docker daemon not available"
    skip_lab "10-mysql-undo-history-list" "Docker daemon not available"
  fi

  if has_docker && [[ "$(uname -s)" == "Linux" ]] && [[ "${ALLOW_CONNTRACK_TUNE:-0}" == "1" ]]; then
    run_lab "04-conntrack-table-full"
  else
    skip_lab "04-conntrack-table-full" "Requires Linux + Docker + ALLOW_CONNTRACK_TUNE=1 (disposable VM)"
  fi

  if has_docker && command -v kind >/dev/null 2>&1 && command -v kubectl >/dev/null 2>&1; then
    run_lab "14-k8s-webhook-self-lock"
  else
    skip_lab "14-k8s-webhook-self-lock" "Requires Docker + kind + kubectl"
  fi
fi

echo ""
echo "================================================================"
echo " labs/verify_all.sh (${MODE}): pass=${PASS_COUNT} skip=${SKIP_COUNT} fail=${FAIL_COUNT}"
echo "================================================================"

if [[ "${FAIL_COUNT}" -gt 0 ]]; then
  exit 1
fi
