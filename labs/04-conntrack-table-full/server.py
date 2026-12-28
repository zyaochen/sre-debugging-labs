#!/usr/bin/env python3
"""Minimal HTTP backend for Lab 04 (nf_conntrack table exhaustion).

Tracks accepted requests and returns 200 OK with zero errors, reproducing
the DBG-04 red herring: backend logs stay completely clean because dropped
SYN packets never reach user space.
"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "18084"))
BIND = os.environ.get("BIND", "0.0.0.0")

LOCK = threading.Lock()
ACCEPTED = 0


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        global ACCEPTED
        if self.path == "/stats":
            with LOCK:
                body = json.dumps({"accepted": ACCEPTED, "backend_errors": 0}).encode(
                    "utf-8"
                )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        with LOCK:
            ACCEPTED += 1
        body = b"ok\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def main():
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    print(f"[lab04-server] listening on {BIND}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
