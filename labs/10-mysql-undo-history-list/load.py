#!/usr/bin/env python3
"""Reproduce InnoDB Undo History List inflation and MVCC read slowdown for Lab 10.

Uses only the Python 3 standard library by invoking the MySQL client inside the
Docker Compose service (no third-party DB driver required).
"""

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

COMPOSE_FILE = Path(__file__).resolve().parent / "docker-compose.yml"
REPRO_SQL = Path(__file__).resolve().parent / "repro.sql"
MYSQL_CMD = [
    "docker",
    "compose",
    "-f",
    str(COMPOSE_FILE),
    "exec",
    "-T",
    "mysql",
    "mysql",
    "-uroot",
    "-plabpass",
    "labdb",
]


def run_sql(sql, batch=False):
    cmd = list(MYSQL_CMD)
    if batch:
        cmd.append("--batch")
    proc = subprocess.run(
        cmd,
        input=sql,
        text=True,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def get_history_list_length():
    out = run_sql("SHOW ENGINE INNODB STATUS\\G")
    match = re.search(r"History list length\s+(\d+)", out)
    return int(match.group(1)) if match else -1


def get_active_trx():
    out = run_sql(
        "SELECT trx_id, trx_state, trx_mysql_thread_id, "
        "TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS age_sec "
        "FROM information_schema.innodb_trx ORDER BY trx_started;",
        batch=True,
    )
    return out.strip()


def measure_explain_analyze(rounds=5):
    query = (
        "EXPLAIN ANALYZE SELECT SUM(amount), COUNT(*) FROM orders "
        "WHERE user_id = 42 AND status = 1;"
    )
    latencies = []
    last_plan = ""
    for _ in range(rounds):
        t0 = time.perf_counter()
        last_plan = run_sql(query, batch=True).strip()
        latencies.append((time.perf_counter() - t0) * 1000.0)
    latencies.sort()
    median_ms = round(latencies[len(latencies) // 2], 2)
    return median_ms, last_plan


def churn_updates(batches):
    sql_lines = []
    for i in range(batches):
        sql_lines.append(
            f"UPDATE orders SET amount = amount + 1, payload = REPEAT('{chr(97 + (i % 26))}', 180) "
            "WHERE id <= 1500;"
        )
    run_sql("\n".join(sql_lines))


def main():
    parser = argparse.ArgumentParser(
        description="Run Lab 10 MySQL History List experiment."
    )
    parser.add_argument(
        "--batches", type=int, default=35, help="number of hot-table UPDATE batches"
    )
    parser.add_argument(
        "--purge-wait", type=int, default=8, help="seconds to wait for InnoDB purge"
    )
    args = parser.parse_args()

    # 1. Seed schema & baseline measurement
    run_sql(REPRO_SQL.read_text(encoding="utf-8"))
    baseline_hll = get_history_list_length()
    baseline_ms, _ = measure_explain_analyze(rounds=3)

    # 2. Open an uncommitted REPEATABLE READ snapshot transaction that pins InnoDB purge
    holder = subprocess.Popen(
        MYSQL_CMD,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdin is not None
        holder.stdin.write(
            "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;\n"
            "BEGIN;\n"
            "SELECT COUNT(*) FROM orders WHERE user_id = 42;\n"
        )
        holder.stdin.flush()
        time.sleep(0.5)

        # 3. Rapidly update hot rows while the idle ReadView holds back purge
        churn_updates(args.batches)
        inflated_hll = get_history_list_length()
        trx_snapshot = get_active_trx()
        degraded_ms, degraded_plan = measure_explain_analyze(rounds=5)

        # 4. Fix: commit the long-running snapshot transaction so purge threads can reclaim undo
        holder.stdin.write("COMMIT;\nQUIT;\n")
        holder.stdin.flush()
        holder.wait(timeout=10)
    finally:
        if holder.poll() is None:
            holder.kill()

    # Wait briefly for InnoDB purge to drain History List
    recovered_hll = inflated_hll
    for _ in range(args.purge_wait):
        time.sleep(1.0)
        recovered_hll = get_history_list_length()
        if recovered_hll < max(inflated_hll // 3, 200):
            break

    recovered_ms, recovered_plan = measure_explain_analyze(rounds=5)

    report = {
        "update_batches": args.batches,
        "baseline_history_list": baseline_hll,
        "inflated_history_list": inflated_hll,
        "recovered_history_list": recovered_hll,
        "baseline_query_ms": baseline_ms,
        "degraded_query_ms": degraded_ms,
        "recovered_query_ms": recovered_ms,
        "active_trx_during_incident": trx_snapshot,
        "degraded_explain_analyze": degraded_plan,
        "recovered_explain_analyze": recovered_plan,
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
