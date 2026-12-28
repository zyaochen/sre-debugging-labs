#!/usr/bin/env bash
set -Eeuo pipefail

# Runs inside a privileged Linux container or disposable Linux VM (root).
# Creates an isolated veth + netns pair with SNAT/MASQUERADE so nf_conntrack
# tracks every short-lived TCP flow, temporarily lowers nf_conntrack_max to a
# safe floor above current host usage, reproduces SYN drop, and restores sysctl.

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "[ERROR] Lab 04 requires a Linux kernel with nf_conntrack." >&2
  exit 1
fi

if [[ "${ALLOW_CONNTRACK_TUNE:-0}" != "1" ]]; then
  echo "[ERROR] Refusing to modify net.netfilter.nf_conntrack_max without ALLOW_CONNTRACK_TUNE=1." >&2
  echo "        Run inside a disposable Linux VM or privileged Docker Linux VM with ALLOW_CONNTRACK_TUNE=1." >&2
  exit 1
fi

NS_SRV="dbg04-srv"
NS_CLI="dbg04-cli"
VETH_SRV="veth-d04-s"
VETH_CLI="veth-d04-c"
SRV_PID=""
ORIG_MAX="$(sysctl -n net.netfilter.nf_conntrack_max 2>/dev/null || echo "")"

if [[ -z "${ORIG_MAX}" ]]; then
  echo "[ERROR] net.netfilter.nf_conntrack_max is unavailable (is nf_conntrack module loaded?)." >&2
  exit 1
fi

cleanup() {
  if [[ -n "${SRV_PID}" ]]; then
    kill "${SRV_PID}" 2>/dev/null || true
    wait "${SRV_PID}" 2>/dev/null || true
  fi
  if [[ -n "${ORIG_MAX}" ]]; then
    sysctl -w "net.netfilter.nf_conntrack_max=${ORIG_MAX}" >/dev/null 2>&1 || true
  fi
  ip netns del "${NS_SRV}" 2>/dev/null || true
  ip netns del "${NS_CLI}" 2>/dev/null || true
}
trap cleanup EXIT

ip netns del "${NS_SRV}" 2>/dev/null || true
ip netns del "${NS_CLI}" 2>/dev/null || true
ip netns add "${NS_SRV}"
ip netns add "${NS_CLI}"
ip link add "${VETH_SRV}" type veth peer name "${VETH_CLI}"
ip link set "${VETH_SRV}" netns "${NS_SRV}"
ip link set "${VETH_CLI}" netns "${NS_CLI}"

ip netns exec "${NS_SRV}" ip link set lo up
ip netns exec "${NS_SRV}" ip addr add 10.204.0.2/24 dev "${VETH_SRV}"
ip netns exec "${NS_SRV}" ip link set "${VETH_SRV}" up

ip netns exec "${NS_CLI}" ip link set lo up
ip netns exec "${NS_CLI}" ip addr add 10.204.0.1/24 dev "${VETH_CLI}"
ip netns exec "${NS_CLI}" ip link set "${VETH_CLI}" up

# Enable stateful tracking & SNAT on the client namespace so every flow enters nf_conntrack.
ip netns exec "${NS_CLI}" iptables -t nat -A POSTROUTING -o "${VETH_CLI}" -j MASQUERADE
ip netns exec "${NS_SRV}" iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT

ip netns exec "${NS_SRV}" python3 /app/server.py >/tmp/lab04-server.log 2>&1 &
SRV_PID=$!
sleep 0.5

CUR_COUNT="$(sysctl -n net.netfilter.nf_conntrack_count)"
TIGHT_MAX=$(( CUR_COUNT + 96 ))
echo "[1/4] Current nf_conntrack_count=${CUR_COUNT}, orig_max=${ORIG_MAX} -> setting tight nf_conntrack_max=${TIGHT_MAX}"
sysctl -w "net.netfilter.nf_conntrack_max=${TIGHT_MAX}" >/dev/null

echo "[2/4] Firing 320 short-lived TCP connections from ${NS_CLI} -> 10.204.0.2:18084 ..."
ip netns exec "${NS_CLI}" python3 /app/client.py --host 10.204.0.2 --port 18084 --count 320 --concurrency 32 --timeout 1.5 \
  | tee /tmp/lab04-buggy.json

echo ""
echo "[3/4] Forensic snapshot (conntrack -S & nstat & backend /stats):"
conntrack -S 2>/dev/null || true
ip netns exec "${NS_SRV}" nstat -az TcpExtListenDrops TcpExtTCPTimeouts 2>/dev/null || true
ip netns exec "${NS_CLI}" curl -fsS http://10.204.0.2:18084/stats 2>/dev/null || true
echo ""

echo "[4/4] Restoring nf_conntrack_max=${ORIG_MAX} and re-running identical 320-connection storm ..."
sysctl -w "net.netfilter.nf_conntrack_max=${ORIG_MAX}" >/dev/null
sleep 1
ip netns exec "${NS_CLI}" python3 /app/client.py --host 10.204.0.2 --port 18084 --count 320 --concurrency 32 --timeout 1.5 \
  | tee /tmp/lab04-fixed.json
