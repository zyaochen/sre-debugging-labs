#!/usr/bin/env python3
"""Concurrent HTTP load generator and cgroups v2 cpu.stat delta collector for Lab 01."""

import argparse
import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


def get_json(url, timeout=15.0):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pct(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    idx = min(max(int((len(sorted_vals) - 1) * p), 0), len(sorted_vals) - 1)
    return round(sorted_vals[idx], 2)


def run_load(base_url, requests, concurrency, threads, iters):
    before = get_json(f"{base_url}/cgroup-stat")
    work_url = f"{base_url}/work?threads={threads}&iters={iters}"

    def one(_):
        t0 = time.perf_counter()
        get_json(work_url)
        return (time.perf_counter() - t0) * 1000.0

    with ThreadPoolExecutor(max_workers=concurrency) as ex:
        lats = sorted(ex.map(one, range(requests)))

    after = get_json(f"{base_url}/cgroup-stat")
    delta_periods = after["nr_periods"] - before["nr_periods"]
    delta_throttled = after["nr_throttled"] - before["nr_throttled"]
    delta_usec = after["throttled_usec"] - before["throttled_usec"]
    delta_ratio = (
        round(delta_throttled / delta_periods, 4) if delta_periods > 0 else 0.0
    )

    return {
        "target": base_url,
        "requests": requests,
        "concurrency": concurrency,
        "p50_ms": pct(lats, 0.50),
        "p95_ms": pct(lats, 0.95),
        "p99_ms": pct(lats, 0.99),
        "max_ms": pct(lats, 1.00),
        "cpu_max": after["cpu_max"],
        "cgroup_version": after["version"],
        "delta_nr_periods": delta_periods,
        "delta_nr_throttled": delta_throttled,
        "delta_throttled_usec": delta_usec,
        "delta_throttled_ratio": delta_ratio,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Drive burst load against Lab 01 worker."
    )
    parser.add_argument("--url", default="http://127.0.0.1:18081")
    parser.add_argument("--requests", type=int, default=32)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--iters", type=int, default=18000)
    args = parser.parse_args()
    result = run_load(
        args.url, args.requests, args.concurrency, args.threads, args.iters
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
