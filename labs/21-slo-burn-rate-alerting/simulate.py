#!/usr/bin/env python3
"""Lab 21: Static-threshold & single-window alerting vs Multi-window Multi-burn-rate SLO alerting.

Zero third-party dependencies (Python 3 standard library only).
Evaluates three canonical production error-rate waveforms against a 99.9% 30-day SLO
(error budget = 0.001):
  1. brief_blip:    1-minute 2% error spike (noise; should NOT wake up on-call)
  2. severe_outage: 12-minute 10% outage (14.4x fast burn must page quickly AND reset <= 5m)
  3. chronic_drift: 180-minute 0.4% steady leak (should NOT page, MUST route to Ticket)
"""

import argparse
import json
import sys

ERROR_BUDGET = 0.001  # 99.9% availability SLO over 30 days


def build_waveforms():
    """Return 1-minute resolution error ratio series for each scenario."""
    # Scenario 1: 120 minutes, single 1-minute blip of 2.0% at t=30
    blip = [0.0001] * 120
    blip[30] = 0.02

    # Scenario 2: 180 minutes, 12-minute 10.0% outage at t=30..41, then clean recovery
    outage = [0.0001] * 180
    for t in range(30, 42):
        outage[t] = 0.10

    # Scenario 3: 300 minutes, steady 0.4% chronic error leak from t=30..209
    chronic = [0.0001] * 300
    for t in range(30, 210):
        chronic[t] = 0.004

    return {
        "brief_blip": {"series": blip, "start": 30, "end": 31},
        "severe_outage": {"series": outage, "start": 30, "end": 42},
        "chronic_drift": {"series": chronic, "start": 30, "end": 210},
    }


def window_avg(series, t, minutes):
    lo = max(0, t - minutes + 1)
    seg = series[lo : t + 1]
    return sum(seg) / len(seg)


def eval_static_threshold(series, threshold=0.003):
    """Buggy baseline: static 1m threshold (>0.3%) pages on brief blips and chronic drift,
    while single long-window (1h) without short-window gate stays firing ~50m after recovery."""
    fast_pages = [t for t, v in enumerate(series) if v > threshold]
    long_only = [t for t in range(len(series)) if window_avg(series, t, 60) > 14.4 * ERROR_BUDGET]
    combined = sorted(set(fast_pages) | set(long_only))
    return {"fast_page_minutes": combined, "med_page_minutes": [], "ticket_minutes": []}


def eval_multi_window_burn(series):
    """Fixed SLO strategy: Google SRE Workbook Ch. 5 multi-window multi-burn-rate.

    - Fast Page (14.4x):  5m AND 60m both > 1.44% -> fast MTTD + <= 5m reset after recovery
    - Medium Page (6x):   30m AND 360m both > 0.60% -> <= 30m reset after recovery
    - Slow Ticket (3x):   120m AND 180m+ both > 0.30% -> work-hours ticket, zero nocturnal page
    """
    fast_pages = []
    med_pages = []
    tickets = []
    for t in range(len(series)):
        r5 = window_avg(series, t, 5)
        r30 = window_avg(series, t, 30)
        r60 = window_avg(series, t, 60)
        r120 = window_avg(series, t, 120)
        r180 = window_avg(series, t, 180)
        r360 = window_avg(series, t, 360)

        is_fast = r5 > 14.4 * ERROR_BUDGET and r60 > 14.4 * ERROR_BUDGET
        is_med = r30 > 6.0 * ERROR_BUDGET and r360 > 6.0 * ERROR_BUDGET
        is_ticket = r120 > 3.0 * ERROR_BUDGET and r180 > 3.0 * ERROR_BUDGET

        if is_fast:
            fast_pages.append(t)
        if is_med:
            med_pages.append(t)
        if not is_fast and not is_med and is_ticket:
            tickets.append(t)
    return {
        "fast_page_minutes": fast_pages,
        "med_page_minutes": med_pages,
        "ticket_minutes": tickets,
    }


def reset_lag(minutes, end):
    post = [t for t in minutes if t >= end]
    return (post[-1] - end + 1) if post else 0


def summarize_scenario(name, meta, res):
    fast = res["fast_page_minutes"]
    med = res["med_page_minutes"]
    pages = sorted(set(fast) | set(med))
    tickets = res["ticket_minutes"]
    start, end = meta["start"], meta["end"]
    in_window = [t for t in pages if t >= start]
    mttd = (in_window[0] - start) if in_window else None
    return {
        "scenario": name,
        "paged": len(pages) > 0,
        "fast_paged": len(fast) > 0,
        "fast_reset_lag_minutes": reset_lag(fast, end),
        "med_reset_lag_minutes": reset_lag(med, end),
        "ticketed": len(tickets) > 0,
        "mttd_minutes": mttd,
    }


def run(mode):
    waves = build_waveforms()
    evaluator = eval_static_threshold if mode == "buggy" else eval_multi_window_burn
    results = {}
    for name, meta in waves.items():
        res = evaluator(meta["series"])
        results[name] = summarize_scenario(name, meta, res)
    return {"mode": mode, "slo": 0.999, "scenarios": results}


def main():
    parser = argparse.ArgumentParser(description="Lab 21 SLO burn-rate alerting simulator")
    parser.add_argument("--mode", choices=["buggy", "fixed"], default="fixed")
    args = parser.parse_args()
    json.dump(run(args.mode), sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
