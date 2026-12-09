"""Generate the year-end review checklist from the existing assessment entry.

Reads the 120 archived boxes and their latest catalog assessments, normalizes
scan-duplicated summaries, applies the 20-seat policy (permanent protection
and per-series cap) and writes the checklist as JSON.  The batch is durable
and resumable:

    python -m scripts.review_checklist --seats 20
    python -m scripts.review_checklist --batch-no RB-2026-YEAREND \
        --out artifacts/review-2026.json

Crash-drill / resume example (the first invocation stops after committing two
scoring chunks; the second continues from the checkpoint):

    python -m scripts.review_checklist --interrupt-after-chunks 2
    python -m scripts.review_checklist --interrupt-after-chunks 2 --resume

Environment: DATABASE_URL (and the usual core config variables) must be set,
as for the API and worker.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

# Allow ``python scripts/review_checklist.py`` as well as ``python -m``.
_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from core.bootstrap import migrate  # noqa: E402
from domain.review_batch import ReviewInterrupted, build_year_end_checklist  # noqa: E402


def _json_default(value: Any):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, tuple):
        return list(value)
    return str(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the year-end 20-seat review checklist from catalog assessments.",
    )
    parser.add_argument("--batch-no", help="Durable batch key (default: RB-<year>-YEAREND)")
    parser.add_argument("--seats", type=int, default=20, help="Number of review seats (default 20)")
    parser.add_argument(
        "--max-per-series", type=int, default=None,
        help="Per-series seat cap (default: ceil(seats/2))",
    )
    parser.add_argument(
        "--series", action="append", default=None,
        help="Restrict to a series code; repeat for several series",
    )
    parser.add_argument("--out", help="Write the JSON checklist to this file instead of stdout")
    parser.add_argument(
        "--rebuild", action="store_true",
        help="Discard this batch's review rows and regenerate from scratch",
    )
    parser.add_argument(
        "--interrupt-after-chunks", type=int, default=0,
        help="Test hook: stop after N committed scoring chunks",
    )
    parser.add_argument(
        "--interrupt-after-seat-chunks", type=int, default=0,
        help="Test hook: stop after N committed seat-claim chunks",
    )
    parser.add_argument(
        "--resume", action="store_true",
        help="Reuse the batch checkpoint (default behavior for an existing batch)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    migrate()
    started = time.perf_counter()
    try:
        view = build_year_end_checklist(
            batch_no=args.batch_no,
            seats=args.seats,
            max_per_series=args.max_per_series,
            series_scope=args.series,
            actor="review-cli",
            rebuild=args.rebuild,
            interrupt_after_chunks=args.interrupt_after_chunks,
            interrupt_after_seat_chunks=args.interrupt_after_seat_chunks,
        )
    except ReviewInterrupted as exc:
        payload = {
            "interrupted": True,
            "batch_no": exc.batch_no,
            "stage": exc.stage,
            "processed_count": exc.processed_count,
            "seat_count": exc.seat_count,
            "hint": "Run the same command again (same --batch-no) to resume from the checkpoint.",
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default))
        return 3

    wall_ms = int((time.perf_counter() - started) * 1000)
    payload = {
        "batch_no": view["batch_no"],
        "year": view["year"],
        "status": view["status"],
        "seat_limit": view["seat_limit"],
        "max_per_series": view["max_per_series"],
        "total_candidates": view["total_count"],
        "seat_count": view["item_count"],
        "generation_elapsed_ms": view["elapsed_ms"],
        "cli_wall_ms": wall_ms,
        "within_8_seconds": wall_ms < 8000,
        "checklist": view["checklist"],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, default=_json_default)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
        print(
            f"checklist: {view['item_count']} seats / {view['total_count']} boxes "
            f"in {wall_ms} ms -> {out_path}",
            file=sys.stderr,
        )
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
