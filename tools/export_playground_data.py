#!/usr/bin/env python3
"""Export deterministic 18-case forensics dataset for the browser playground.

Calls tools/forensics.py (seed=42) directly so every terminal snapshot, red
herring, root-cause metric, and waveform point shown in playground/ is
byte-aligned with the verified CLI engine.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
DEFAULT_OUT = REPO_ROOT / "playground" / "data" / "forensics_cases.json"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import forensics


def build_bundle(seed: int = 42) -> dict[str, Any]:
    cases: list[dict[str, Any]] = []
    for fn in forensics.CASES.values():
        data = fn(seed)
        cases.append(
            {
                "case_id": data["case_id"],
                "chapter": data["chapter"],
                "slug": data["slug"],
                "domain": data["domain"],
                "title": data["title"],
                "alert": data["alert"],
                "snapshots": data["snapshots"],
                "red_herrings": data["red_herrings"],
                "root_cause": {
                    "mechanism": data["root_cause"]["mechanism"],
                    "metrics": data["root_cause"]["metrics"],
                },
                "plot_spec": data["plot_spec"],
            }
        )
    return {
        "schema_version": "1.0",
        "seed": seed,
        "cases": cases,
    }


def write_bundle(out_path: Path = DEFAULT_OUT, seed: int = 42) -> dict[str, Any]:
    bundle = build_bundle(seed=seed)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    out_path.write_text(payload, encoding="utf-8")
    return bundle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export 18 forensics cases to playground/data/forensics_cases.json."
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    bundle = build_bundle(seed=args.seed)
    expected = json.dumps(bundle, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.check:
        if not args.out.is_file() or args.out.read_text(encoding="utf-8") != expected:
            print(
                f"STALE: {args.out} differs from forensics.py output", file=sys.stderr
            )
            return 1
        print(f"OK: {args.out} matches forensics.py ({len(bundle['cases'])} cases)")
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(expected, encoding="utf-8")
    print(f"wrote {args.out} ({len(bundle['cases'])} cases)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
