#!/usr/bin/env bash
set -Eeuo pipefail

LAB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TMP_DIR="$(mktemp -d)"
cleanup() { rm -rf "${TMP_DIR}"; }
trap cleanup EXIT

python3 "${LAB_DIR}/simulate.py" --mode=buggy >"${TMP_DIR}/buggy.json"
python3 "${LAB_DIR}/simulate.py" --mode=fixed >"${TMP_DIR}/fixed.json"

python3 - "${TMP_DIR}/buggy.json" "${TMP_DIR}/fixed.json" <<'PY'
import json, sys

b = json.loads(open(sys.argv[1], encoding="utf-8").read())["scenarios"]
f = json.loads(open(sys.argv[2], encoding="utf-8").read())["scenarios"]

errors = []
# Buggy baseline: noisy on brief blip & chronic drift, and slow reset on severe outage.
if not b["brief_blip"]["paged"]:
    errors.append("expected buggy baseline to false-page on 1m brief_blip")
if not b["chronic_drift"]["paged"]:
    errors.append("expected buggy baseline to wake on-call on chronic_drift")
if b["severe_outage"]["fast_reset_lag_minutes"] < 40:
    errors.append(
        f"expected buggy single-window reset lag >=40m, got {b['severe_outage']['fast_reset_lag_minutes']}m"
    )

# Fixed multi-window burn rate:
if f["brief_blip"]["paged"]:
    errors.append("fixed burn-rate should NOT page on 1m brief_blip")
if not f["severe_outage"]["fast_paged"]:
    errors.append("fixed 14.4x fast burn MUST page on severe_outage")
if f["severe_outage"]["mttd_minutes"] is None or f["severe_outage"]["mttd_minutes"] > 10:
    errors.append(f"expected fast MTTD <=10m on severe_outage, got {f['severe_outage']['mttd_minutes']}m")
if f["severe_outage"]["fast_reset_lag_minutes"] > 5:
    errors.append(
        f"expected 14.4x fast page reset <=5m (short window), got {f['severe_outage']['fast_reset_lag_minutes']}m"
    )
if f["chronic_drift"]["paged"]:
    errors.append("fixed burn-rate should NOT page on chronic 0.4% drift")
if not f["chronic_drift"]["ticketed"]:
    errors.append("fixed burn-rate MUST open a ticket on chronic 0.4% drift")

print(
    f"buggy: blip_paged={b['brief_blip']['paged']} "
    f"outage_reset={b['severe_outage']['fast_reset_lag_minutes']}m "
    f"chronic_paged={b['chronic_drift']['paged']}"
)
print(
    f"fixed: blip_paged={f['brief_blip']['paged']} "
    f"outage_mttd={f['severe_outage']['mttd_minutes']}m "
    f"outage_fast_reset={f['severe_outage']['fast_reset_lag_minutes']}m "
    f"chronic_paged={f['chronic_drift']['paged']}/ticketed={f['chronic_drift']['ticketed']}"
)

if errors:
    for e in errors:
        print(f"[FAIL] {e}", file=sys.stderr)
    sys.exit(1)

print("[PASS] Lab 21 verified: zero blip noise, fast outage page/reset (<=5m vs 48m+), chronic drift routed to ticket")
PY
