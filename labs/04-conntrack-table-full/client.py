#!/usr/bin/env python3
"""Short-lived TCP connection storm generator for Lab 04 (nf_conntrack exhaustion).

Opens fresh TCP connections with Connection: close so each connection allocates
an nf_conntrack entry and lingers in TIME_WAIT, triggering SYN drops once
nf_conntrack_count reaches nf_conntrack_max.
"""

import argparse
import json
import socket
import time
from concurrent.futures import ThreadPoolExecutor


def pct(sorted_vals, p):
    if not sorted_vals:
        return 0.0
    idx = min(max(int((len(sorted_vals) - 1) * p), 0), len(sorted_vals) - 1)
    return round(sorted_vals[idx], 2)


def probe_once(host, port, timeout):
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(b"GET / HTTP/1.1\r\nHost: lab04\r\nConnection: close\r\n\r\n")
            data = sock.recv(256)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if b"200 OK" in data:
                return True, elapsed_ms, ""
            return False, elapsed_ms, "non-200"
    except TimeoutError:
        return False, (time.perf_counter() - t0) * 1000.0, "timeout"
    except OSError as exc:
        return False, (time.perf_counter() - t0) * 1000.0, type(exc).__name__


def main():
    parser = argparse.ArgumentParser(
        description="Drive short-lived TCP storm for Lab 04."
    )
    parser.add_argument("--host", default="10.204.0.2")
    parser.add_argument("--port", type=int, default=18084)
    parser.add_argument("--count", type=int, default=350)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--timeout", type=float, default=1.5)
    args = parser.parse_args()

    ok_lats = []
    timeouts = 0
    other_errors = 0

    with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        results = list(
            ex.map(
                lambda _: probe_once(args.host, args.port, args.timeout),
                range(args.count),
            )
        )

    for ok, lat_ms, err in results:
        if ok:
            ok_lats.append(lat_ms)
        elif err == "timeout":
            timeouts += 1
        else:
            other_errors += 1

    ok_lats.sort()
    report = {
        "target": f"{args.host}:{args.port}",
        "attempted": args.count,
        "succeeded": len(ok_lats),
        "timeouts": timeouts,
        "other_errors": other_errors,
        "ok_p50_ms": pct(ok_lats, 0.50),
        "ok_p99_ms": pct(ok_lats, 0.99),
        "ok_max_ms": pct(ok_lats, 1.00),
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
