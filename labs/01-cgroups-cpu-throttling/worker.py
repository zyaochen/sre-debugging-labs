#!/usr/bin/env python3
"""Multi-threaded CPU burst HTTP worker for Lab 01 (cgroups v2 CPU throttling).

Uses hashlib.pbkdf2_hmac so Python releases the GIL and all worker threads
consume real OS CPU time concurrently, exhausting a tight CFS cpu.max quota
within a few milliseconds of each 100ms period.
"""

import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEFAULT_THREADS = int(os.environ.get("BURST_THREADS", "4"))
DEFAULT_ITERS = int(os.environ.get("BURST_ITERS", "18000"))
PORT = int(os.environ.get("PORT", "8080"))

POOL = ThreadPoolExecutor(max_workers=max(DEFAULT_THREADS * 4, 16))


def read_cgroup_cpu_stat():
    """Read cgroups v2 /sys/fs/cgroup/cpu.stat (or v1 fallback)."""
    info = {
        "version": "unknown",
        "cpu_max": "unconstrained",
        "nr_periods": 0,
        "nr_throttled": 0,
        "throttled_usec": 0,
        "throttled_ratio": 0.0,
    }
    v2_stat = Path("/sys/fs/cgroup/cpu.stat")
    v2_max = Path("/sys/fs/cgroup/cpu.max")
    v1_stat = Path("/sys/fs/cgroup/cpu/cpu.stat")

    if v2_stat.is_file():
        info["version"] = "v2"
        if v2_max.is_file():
            info["cpu_max"] = v2_max.read_text(encoding="utf-8").strip()
        for line in v2_stat.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in (
                "nr_periods",
                "nr_throttled",
                "throttled_usec",
            ):
                info[parts[0]] = int(parts[1])
    elif v1_stat.is_file():
        info["version"] = "v1"
        for line in v1_stat.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2:
                if parts[0] == "nr_periods":
                    info["nr_periods"] = int(parts[1])
                elif parts[0] == "nr_throttled":
                    info["nr_throttled"] = int(parts[1])
                elif parts[0] == "throttled_time":
                    info["throttled_usec"] = int(parts[1]) // 1000

    if info["nr_periods"] > 0:
        info["throttled_ratio"] = round(info["nr_throttled"] / info["nr_periods"], 4)
    return info


def _cpu_unit(iters, seed):
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        f"lab01-burst-{seed}".encode("ascii"),
        b"cgroups-v2-cfs-quota",
        iters,
    )
    return digest[0]


class Lab01Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, payload, status=200):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            self._send_json({"status": "ok"})
            return
        if parsed.path == "/cgroup-stat":
            self._send_json(read_cgroup_cpu_stat())
            return
        if parsed.path == "/work":
            qs = parse_qs(parsed.query)
            threads = int(qs.get("threads", [DEFAULT_THREADS])[0])
            iters = int(qs.get("iters", [DEFAULT_ITERS])[0])
            t0 = time.perf_counter()
            futs = [POOL.submit(_cpu_unit, iters, i) for i in range(threads)]
            checksum = sum(f.result() for f in futs)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._send_json(
                {
                    "ok": True,
                    "threads": threads,
                    "iters": iters,
                    "checksum": checksum,
                    "server_elapsed_ms": round(elapsed_ms, 2),
                }
            )
            return
        self._send_json({"error": "not found"}, status=404)


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Lab01Handler)
    print(
        f"[lab01] worker listening on 0.0.0.0:{PORT} threads={DEFAULT_THREADS} iters={DEFAULT_ITERS}",
        flush=True,
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
