#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CLUSTER_NAME="${LAB14_CLUSTER:-dbg14-webhook-lock}"
CTX="kind-${CLUSTER_NAME}"

if [[ "${1:-}" == "clean" ]]; then
  if command -v kind >/dev/null 2>&1; then
    kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
  fi
  echo "[clean] kind cluster ${CLUSTER_NAME} deleted."
  exit 0
fi

for tool in docker kind kubectl; do
  if ! command -v "${tool}" >/dev/null 2>&1; then
    echo "[ERROR] ${tool} is required for Lab 14 (Kubernetes webhook self-lock)." >&2
    exit 1
  fi
done
if ! docker info >/dev/null 2>&1; then
  echo "[ERROR] Docker daemon is not running." >&2
  exit 1
fi

cleanup() {
  kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[1/5] Creating ephemeral kind cluster '${CLUSTER_NAME}' ..."
kind delete cluster --name "${CLUSTER_NAME}" >/dev/null 2>&1 || true
kind create cluster --name "${CLUSTER_NAME}" --config "${LAB_DIR}/kind-config.yaml" --wait 90s

echo ""
echo "[2/5] Deploying 0-endpoint webhook service and buggy failurePolicy=Fail webhook ..."
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/01-webhook-namespace-and-svc.yaml"
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/02-buggy-webhook.yaml"

echo ""
echo "[3/5] Reproducing self-lock deadlock:"
echo "  (a) Scaling webhook-guard from 0 -> 1 cannot even schedule its OWN Pod:"
kubectl --context "${CTX}" scale deployment/webhook-guard -n webhook-lab --replicas=1
sleep 3
echo "  (b) Direct Pod creation fails immediately against 0-endpoint webhook:"
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/03-test-pod.yaml" || true

echo ""
echo "[4/5] Forensic evidence (webhook config + 0 Endpoints + ReplicaSet FailedCreate):"
kubectl --context "${CTX}" get validatingwebhookconfigurations dbg14-pod-guard \
  -o custom-columns='NAME:.metadata.name,WEBHOOK:.webhooks[0].name,POLICY:.webhooks[0].failurePolicy,NS_SELECTOR:.webhooks[0].namespaceSelector'
kubectl --context "${CTX}" get endpoints -n webhook-lab webhook-guard
kubectl --context "${CTX}" get events -n webhook-lab --sort-by='.lastTimestamp' | tail -n 10

echo ""
echo "[5/5] Applying break-glass fix (namespaceSelector exclusion + failurePolicy=Ignore) ..."
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/04-fixed-webhook.yaml"
kubectl --context "${CTX}" apply -f "${LAB_DIR}/manifests/03-test-pod.yaml"
kubectl --context "${CTX}" get pods -n webhook-lab
