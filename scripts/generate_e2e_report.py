#!/usr/bin/env python3
"""Regenerate E2E latency report from an existing call latency JSON."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from agent.e2e_latency_report import save_e2e_latency_report_from_dict


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate E2E latency report from call JSON")
    parser.add_argument(
        "call_json",
        nargs="?",
        default=str(_ROOT / "reports" / "calls" / "call-9739194447" / "latest.json"),
        help="Path to call latency latest.json",
    )
    args = parser.parse_args()
    path = Path(args.call_json)
    if not path.is_file():
        print(f"File not found: {path}", file=sys.stderr)
        return 1
    data = json.loads(path.read_text(encoding="utf-8"))
    out = save_e2e_latency_report_from_dict(data)
    if out:
        print(f"E2E report saved: {out}")
        return 0
    print("Failed to save E2E report", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
