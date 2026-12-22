"""Offline read-only telemetry inspection; never imports the Discord bot or its keys."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from core.audit_redaction import redact
from core.llm_logger import AuditStore


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs-dir", type=Path, default=PROJECT_ROOT / "logs")
    commands = parser.add_subparsers(dest="command", required=True)
    top = commands.add_parser("top", help="Requests with the most LLM attempts")
    top.add_argument("--limit", type=int, default=10)
    totals = commands.add_parser("totals", help="Token and credit totals")
    totals.add_argument("--by", choices=("route", "model", "date", "all"), default="all")
    lookup = commands.add_parser("lookup", help="Finalized traces in call order")
    ids = lookup.add_mutually_exclusive_group(required=True)
    ids.add_argument("--request-id")
    ids.add_argument("--trace-id")
    args = parser.parse_args(argv)
    store = AuditStore(args.logs_dir)
    try:
        if args.command == "top":
            if not 1 <= args.limit <= 1000:
                parser.error("--limit must be between 1 and 1000")
            result = store.query(
                "SELECT * FROM request_summaries ORDER BY total_llm_calls DESC, started_at_utc DESC LIMIT ?",
                (args.limit,),
            )
        elif args.command == "totals":
            groups = {
                "route": "role_or_route", "model": "model_used",
                "date": "substr(timestamp_utc,1,10)",
                "all": "role_or_route,model_used,substr(timestamp_utc,1,10)",
            }[args.by]
            result = store.query(
                f"SELECT {groups}, COUNT(*) AS calls, SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, SUM(reasoning_tokens) AS reasoning_tokens, "
                "SUM(cached_tokens) AS cached_tokens, SUM(total_tokens) AS total_tokens, "
                "SUM(cost_credits) AS cost_credits, SUM(cost_credits IS NULL) AS unknown_cost_calls "
                f"FROM llm_calls GROUP BY {groups} ORDER BY calls DESC",
            )
        else:
            result = store.traces(request_id=args.request_id, trace_id=args.trace_id)
        print(json.dumps(redact(result), indent=2, ensure_ascii=True))
        return 0
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f"Could not read telemetry ({type(exc).__name__}). Check --logs-dir and the audit files.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
