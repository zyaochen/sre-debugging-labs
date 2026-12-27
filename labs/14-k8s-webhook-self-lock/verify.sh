#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLUSTER_NAME="${LAB14_CLUSTER:-dbg14-webhook-lock}"
CTX="kind-${CLUSTER_NAME}"

for tool in docker kind kubectl; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "[ERROR] ${tool} is required to verify Lab 14." >&2
    exit 1
  fi
done
if ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is not running." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
  kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
kind create cluster --name "${CLUSTER_NAME}" --config "${LAB_DIR}/kind-config.yaml" --wait 90s >/dev/null

kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/01-webhook-namespace-and-svc.yaml" >/dev/null
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/02-buggy-webhook.yaml" >/dev/null

# Phase 1: buggy webhook must block Pod creation with webhook error
if kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/03-test-pod.yaml" >"${TMP_DIR}/buggy.out" 2>&1; then
  echo "[FAIL] expected Pod creation to be rejected by buggy failurePolicy=Fail webhook" >&2
  exit 1
fi

if ! grep -qi "failed calling webhook" "${TMP_DIR}/buggy.out"; then
  echo "[FAIL] unexpected error output (expected 'failed calling webhook'):" >&2
  cat "${TMP_DIR}/buggy.out" >&2
  exit 1
fi

# Phase 2: apply break-glass fix and confirm Pod creation succeeds immediately
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/04-fixed-webhook.yaml" >/dev/null
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/03-test-pod.yaml" >/dev/null
kubectl --context "${CTX}" get pod dbg14-canary-pod -n webhook-lab >/dev/null

echo "[PASS] Lab 14 verified: failurePolicy=Fail webhook blocked Pod creation and break-glass fix restored scheduling"
