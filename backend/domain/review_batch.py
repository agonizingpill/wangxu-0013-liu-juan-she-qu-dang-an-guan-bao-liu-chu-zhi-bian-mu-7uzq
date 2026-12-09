"""Durable year-end review batch: checkpointed generation and resume.

Pipeline (each boundary is committed independently):

1. ``normalize_score`` -- scan the stable accession-ordered source population
   from the existing assessment entry (``archive_boxes`` + latest
   ``catalog_assessments``), normalize every summary and score it.  Results
   are upserted into ``review_candidates`` in chunks; ``processed_count`` is
   the resume cursor.
2. ``claim_seats`` -- the pure allocation policy produces a deterministic
   seat plan; seats are claimed in chunks into ``review_batch_items``.  The
   ``(batch_no, seat_no)`` primary key and ``(batch_no, accession)`` unique
   constraint make duplicate occupation impossible; resume only fills the
   committed prefix.
3. ``completed`` -- the checklist snapshot is stored and returned.

A session-level advisory lock per batch serializes concurrent runners.
The module only SELECTs from ``disposition_*`` tables: regenerating or
resuming a review list can never overwrite signed handoff rows.
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import date, datetime
from collections import defaultdict
from typing import Any, Iterable

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from core.config import DATABASE_URL
from core.db import transaction
from core.errors import DomainError
from domain.review_selection import (
    DEFAULT_SEATS,
    Candidate,
    allocate,
    compute_risk_score,
    series_cap_for,
)
from domain.review_text import normalize_summary

CHUNK_SIZE = 20
SEAT_CHUNK = 5
LOCK_NAMESPACE = "review-roster"

SOURCE_SQL = """
SELECT b.accession,
       b.series_code,
       b.description,
       b.closed_on,
       a.id AS assessment_id,
       a.category AS assessment_category,
       a.confidence AS confidence,
       a.matched_terms AS matched_terms,
       l.manifest_no AS signed_manifest
FROM archive_boxes b
LEFT JOIN LATERAL (
    SELECT id, category, confidence, matched_terms
    FROM catalog_assessments
    WHERE accession = b.accession
    ORDER BY assessed_at DESC, id DESC
    LIMIT 1
) a ON TRUE
LEFT JOIN disposition_manifest_lines l ON l.accession = b.accession
WHERE (%(series_scope)s::text[] IS NULL OR b.series_code = ANY(%(series_scope)s::text[]))
ORDER BY b.accession
"""

CANDIDATE_UPSERT_SQL = """
INSERT INTO review_candidates (
    batch_no, accession, series_code, assessment_id, category, confidence,
    matched_terms, risk_score, risk_signals, risk_lines, clean_summary,
    raw_digest, duplicate_removed, doubled_collapsed, single_line, signed,
    manifest_no, hold_nos
) VALUES (
    %(batch_no)s, %(accession)s, %(series_code)s, %(assessment_id)s, %(category)s,
    %(confidence)s, %(matched_terms)s, %(risk_score)s, %(risk_signals)s,
    %(risk_lines)s, %(clean_summary)s, %(raw_digest)s, %(duplicate_removed)s,
    %(doubled_collapsed)s, %(single_line)s, %(signed)s, %(manifest_no)s, %(hold_nos)s
)
ON CONFLICT (batch_no, accession) DO UPDATE SET
    series_code = EXCLUDED.series_code,
    assessment_id = EXCLUDED.assessment_id,
    category = EXCLUDED.category,
    confidence = EXCLUDED.confidence,
    matched_terms = EXCLUDED.matched_terms,
    risk_score = EXCLUDED.risk_score,
    risk_signals = EXCLUDED.risk_signals,
    risk_lines = EXCLUDED.risk_lines,
    clean_summary = EXCLUDED.clean_summary,
    raw_digest = EXCLUDED.raw_digest,
    duplicate_removed = EXCLUDED.duplicate_removed,
    doubled_collapsed = EXCLUDED.doubled_collapsed,
    single_line = EXCLUDED.single_line,
    signed = EXCLUDED.signed,
    manifest_no = EXCLUDED.manifest_no,
    hold_nos = EXCLUDED.hold_nos,
    scored_at = now()
"""

ITEM_INSERT_SQL = """
INSERT INTO review_batch_items (
    batch_no, seat_no, accession, series_code, category, risk_score, risk_rank,
    reason, risk_lines, clean_summary, duplicate_removed, doubled_collapsed,
    single_line, risk_signals, hold_nos, signed, manifest_no, claim_token
) VALUES (
    %(batch_no)s, %(seat_no)s, %(accession)s, %(series_code)s, %(category)s,
    %(risk_score)s, %(risk_rank)s, %(reason)s, %(risk_lines)s,
    %(clean_summary)s, %(duplicate_removed)s, %(doubled_collapsed)s,
    %(single_line)s, %(risk_signals)s, %(hold_nos)s, %(signed)s,
    %(manifest_no)s, %(claim_token)s
)
"""


class ReviewInterrupted(Exception):
    """Raised by the optional crash drill after a committed checkpoint."""

    def __init__(self, batch_no: str, stage: str, processed_count: int, seat_count: int):
        super().__init__(f"Review batch {batch_no} stopped at {stage}")
        self.batch_no = batch_no
        self.stage = stage
        self.processed_count = processed_count
        self.seat_count = seat_count


def default_batch_no(today: date | None = None) -> str:
    return f"RB-{(today or date.today()).year}-YEAREND"


def params_digest(seats: int, max_per_series: int | None, series_scope: list[str] | None) -> str:
    cap = series_cap_for(seats, max_per_series)
    payload = json.dumps(
        {"seats": int(seats), "max_per_series": cap, "series": sorted(series_scope or [])},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def create_batch_row(
    conn,
    *,
    batch_no: str,
    seats: int = DEFAULT_SEATS,
    max_per_series: int | None = None,
    series_scope: list[str] | None = None,
    actor: str = "system",
) -> dict[str, Any]:
    cap = series_cap_for(seats, max_per_series)
    scope = sorted(series_scope or [])
    row = conn.execute(
        """
        INSERT INTO review_batches
            (batch_no, year, seat_limit, max_per_series, series_scope, params_digest,
             status, stage, created_by)
        VALUES (%s, EXTRACT(YEAR FROM current_date)::int, %s, %s, %s, %s, 'created', 'init', %s)
        RETURNING *
        """,
        (
            batch_no, int(seats), cap, Jsonb({"series": scope}),
            params_digest(seats, max_per_series, scope), actor,
        ),
    ).fetchone()
    return dict(row)


def reset_batch(conn, batch_no: str) -> None:
    """Drop only this batch's review rows and rewind its checkpoint.

    Disposition tables are never touched.
    """
    conn.execute("DELETE FROM review_batch_items WHERE batch_no=%s", (batch_no,))
    conn.execute("DELETE FROM review_candidates WHERE batch_no=%s", (batch_no,))
    conn.execute(
        """
        UPDATE review_batches SET
            status='created', stage='init', total_count=0, processed_count=0,
            seat_count=0, elapsed_ms=NULL, checklist=NULL, completed_at=NULL,
            updated_at=now()
        WHERE batch_no=%s
        """,
        (batch_no,),
    )


def _connect():
    return psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=5)


def _load_hold_map(conn) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    rows = conn.execute(
        "SELECT series_code, accession, hold_no FROM retention_holds "
        "WHERE lifted_at IS NULL ORDER BY hold_no"
    ).fetchall()
    by_box: dict[str, list[str]] = defaultdict(list)
    by_series: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if row["accession"]:
            by_box[row["accession"]].append(row["hold_no"])
        else:
            by_series[row["series_code"]].append(row["hold_no"])
    return by_box, by_series


def _build_candidate(row: dict[str, Any], hold_by_box, hold_by_series) -> Candidate:
    normalized = normalize_summary(row["description"])
    hold_nos = tuple(sorted(set(
        list(hold_by_box.get(row["accession"], ()))
        + list(hold_by_series.get(row["series_code"], ()))
    )))
    score, signals = compute_risk_score(
        category=row["assessment_category"],
        confidence=row["confidence"],
        matched_terms=row["matched_terms"],
        risk_lines=normalized.risk_lines,
        hold_nos=hold_nos,
        signed_manifest=row["signed_manifest"],
    )
    digest = hashlib.sha256(
        (normalized.raw or "").encode("utf-8")
    ).hexdigest()
    return Candidate(
        accession=row["accession"],
        series_code=row["series_code"],
        description=row["description"],
        risk_lines=normalized.risk_lines,
        clean_summary=normalized.clean_summary,
        category=row["assessment_category"],
        confidence=row["confidence"],
        matched_terms=row["matched_terms"],
        hold_nos=hold_nos,
        signed_manifest=row["signed_manifest"],
        duplicate_removed=normalized.duplicate_removed,
        doubled_collapsed=normalized.doubled_collapsed,
        single_line=normalized.single_line,
        risk_score=score,
        risk_signals=signals,
    ), normalized, digest


def _candidate_params(batch_no: str, candidate: Candidate, normalized, digest: str) -> dict[str, Any]:
    return {
        "batch_no": batch_no,
        "accession": candidate.accession,
        "series_code": candidate.series_code,
        "assessment_id": getattr(candidate, "assessment_id", None),
        "category": candidate.category,
        "confidence": candidate.confidence,
        "matched_terms": candidate.matched_terms,
        "risk_score": candidate.risk_score,
        "risk_signals": Jsonb(list(candidate.risk_signals)),
        "risk_lines": Jsonb(list(candidate.risk_lines)),
        "clean_summary": candidate.clean_summary,
        "raw_digest": digest,
        "duplicate_removed": candidate.duplicate_removed,
        "doubled_collapsed": candidate.doubled_collapsed,
        "single_line": candidate.single_line,
        "signed": candidate.signed_manifest is not None,
        "manifest_no": candidate.signed_manifest,
        "hold_nos": Jsonb(list(candidate.hold_nos)),
    }


def _item_params(batch_no: str, plan) -> dict[str, Any]:
    return {
        "batch_no": batch_no,
        "seat_no": plan.seat_no,
        "accession": plan.accession,
        "series_code": plan.series_code,
        "category": plan.category,
        "risk_score": plan.risk_score,
        "risk_rank": plan.risk_rank,
        "reason": plan.reason,
        "risk_lines": Jsonb(list(plan.risk_lines)),
        "clean_summary": plan.clean_summary,
        "duplicate_removed": plan.duplicate_removed,
        "doubled_collapsed": plan.doubled_collapsed,
        "single_line": plan.single_line,
        "risk_signals": Jsonb(list(plan.risk_signals)),
        "hold_nos": Jsonb(list(plan.hold_nos)),
        "signed": plan.signed_manifest is not None,
        "manifest_no": plan.signed_manifest,
        "claim_token": uuid.uuid4().hex,
    }


def _item_dict(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "seat_no": row["seat_no"],
        "accession": row["accession"],
        "series_code": row["series_code"],
        "category": row["category"],
        "risk_score": row["risk_score"],
        "risk_rank": row["risk_rank"],
        "reason": row["reason"],
        "risk_lines": row["risk_lines"],
        "clean_summary": row["clean_summary"],
        "duplicate_removed": row["duplicate_removed"],
        "doubled_collapsed": row["doubled_collapsed"],
        "single_line": row["single_line"],
        "risk_signals": row["risk_signals"],
        "hold_nos": row["hold_nos"],
        "signed_handoff": row["signed"],
        "manifest_no": row["manifest_no"],
        "claim_token": row["claim_token"],
        "claimed_at": row["claimed_at"],
    }


def _jsonable(value: Any) -> Any:
    """Convert rows (datetimes/tuples) into JSON-native values for Jsonb."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def batch_view(conn, batch_no: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM review_batches WHERE batch_no=%s", (batch_no,)).fetchone()
    if row is None:
        raise DomainError(404, "Review batch not found")
    items = conn.execute(
        "SELECT * FROM review_batch_items WHERE batch_no=%s ORDER BY seat_no",
        (batch_no,),
    ).fetchall()
    view = dict(row)
    view["series_scope"] = row["series_scope"] if isinstance(row["series_scope"], dict) else json.loads(row["series_scope"] or "{}")
    view["checklist"] = [_item_dict(item) for item in items]
    view["item_count"] = len(items)
    return view


def list_batches(conn, limit: int = 20) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT batch_no, year, seat_limit, max_per_series, status, stage,
               total_count, processed_count, seat_count, elapsed_ms,
               created_by, created_at, updated_at, completed_at
        FROM review_batches
        ORDER BY created_at DESC, batch_no DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [dict(row) for row in rows]


def build_year_end_checklist(
    *,
    batch_no: str | None = None,
    seats: int = DEFAULT_SEATS,
    max_per_series: int | None = None,
    series_scope: Iterable[str] | None = None,
    actor: str = "operator",
    rebuild: bool = False,
    interrupt_after_chunks: int = 0,
    interrupt_after_seat_chunks: int = 0,
) -> dict[str, Any]:
    """Create (or reuse) the year-end batch and run it to completion.

    This is the programmatic/CLI entry point.  Re-running with the same
    ``batch_no`` resumes an interrupted batch instead of creating a second
    roster.
    """
    batch_no = batch_no or default_batch_no()
    scope = sorted(series_scope) if series_scope else None
    with transaction() as conn:
        existing = conn.execute(
            "SELECT batch_no FROM review_batches WHERE batch_no=%s", (batch_no,)
        ).fetchone()
        if existing is None:
            create_batch_row(
                conn, batch_no=batch_no, seats=seats,
                max_per_series=max_per_series, series_scope=scope, actor=actor,
            )
        elif rebuild:
            reset_batch(conn, batch_no)
    return run_batch(
        batch_no,
        interrupt_after_chunks=interrupt_after_chunks,
        interrupt_after_seat_chunks=interrupt_after_seat_chunks,
    )


def run_batch(
    batch_no: str,
    *,
    interrupt_after_chunks: int = 0,
    interrupt_after_seat_chunks: int = 0,
) -> dict[str, Any]:
    """Run (or resume) one batch, committing checkpoints as it advances."""
    started = time.perf_counter()
    conn = _connect()
    lock_acquired = False
    try:
        conn.execute(
            "SELECT pg_advisory_lock(hashtext(%s)::bigint)",
            (f"{LOCK_NAMESPACE}:{batch_no}",),
        )
        lock_acquired = True

        batch = conn.execute(
            "SELECT * FROM review_batches WHERE batch_no=%s", (batch_no,)
        ).fetchone()
        if batch is None:
            raise DomainError(404, "Review batch not found")
        if batch["status"] == "completed":
            return batch_view(conn, batch_no)

        scope_value = batch["series_scope"]
        scope = scope_value.get("series", []) if isinstance(scope_value, dict) else []
        seats = int(batch["seat_limit"])
        cap = batch["max_per_series"]

        hold_by_box, hold_by_series = _load_hold_map(conn)
        rows = conn.execute(SOURCE_SQL, {"series_scope": scope or None}).fetchall()
        total = len(rows)

        conn.execute(
            "UPDATE review_batches SET total_count=%s, status='scoring', "
            "stage='normalize_score', updated_at=now() WHERE batch_no=%s",
            (total, batch_no),
        )
        conn.commit()

        processed = int(batch["processed_count"] or 0)
        if processed > total:
            # Source set shrank/changed under a resumed batch: re-score all.
            processed = 0

        chunk_index = 0
        for start in range(processed, total, CHUNK_SIZE):
            chunk = rows[start:start + CHUNK_SIZE]
            params = []
            for row in chunk:
                candidate, normalized, digest = _build_candidate(
                    row, hold_by_box, hold_by_series
                )
                params.append(_candidate_params(batch_no, candidate, normalized, digest))
            with conn.cursor() as cursor:
                cursor.executemany(CANDIDATE_UPSERT_SQL, params)
            processed = start + len(chunk)
            chunk_index += 1
            conn.execute(
                "UPDATE review_batches SET processed_count=%s, status='scoring', "
                "stage='normalize_score', updated_at=now() WHERE batch_no=%s",
                (processed, batch_no),
            )
            conn.commit()

            if interrupt_after_chunks and chunk_index >= interrupt_after_chunks:
                conn.execute(
                    "UPDATE review_batches SET status='interrupted', "
                    "stage='normalize_score', updated_at=now() WHERE batch_no=%s",
                    (batch_no,),
                )
                conn.commit()
                raise ReviewInterrupted(batch_no, "normalize_score", processed,
                                        int(batch["seat_count"] or 0))

        candidate_rows = conn.execute(
            "SELECT * FROM review_candidates WHERE batch_no=%s ORDER BY accession",
            (batch_no,),
        ).fetchall()
        candidates = [
            Candidate(
                accession=row["accession"],
                series_code=row["series_code"],
                description="",
                risk_lines=tuple(row["risk_lines"] or ()),
                clean_summary=row["clean_summary"],
                category=row["category"],
                confidence=row["confidence"],
                matched_terms=row["matched_terms"],
                hold_nos=tuple(row["hold_nos"] or ()),
                signed_manifest=row["manifest_no"] if row["signed"] else None,
                duplicate_removed=row["duplicate_removed"],
                doubled_collapsed=row["doubled_collapsed"],
                single_line=row["single_line"],
                risk_score=row["risk_score"],
                risk_signals=tuple(row["risk_signals"] or ()),
            )
            for row in candidate_rows
        ]
        allocation = allocate(candidates, seats=seats, max_per_series=cap)

        conn.execute(
            "UPDATE review_batches SET status='claiming', stage='claim_seats', "
            "seat_count=%s, updated_at=now() WHERE batch_no=%s",
            (len(allocation.plans), batch_no),
        )
        conn.commit()

        existing = conn.execute(
            "SELECT seat_no, accession FROM review_batch_items WHERE batch_no=%s",
            (batch_no,),
        ).fetchall()
        claimed_seats = {row["seat_no"]: row["accession"] for row in existing}

        # Resume must extend the SAME deterministic plan.  If the source data
        # changed enough to shift seat assignments, refuse to mix old claims
        # with a new plan; the caller rebuilds the batch explicitly.  The
        # unique constraints remain the last line of defence against double
        # occupation.
        plan_by_seat = {plan.seat_no: plan.accession for plan in allocation.plans}
        for seat_no, accession in claimed_seats.items():
            if plan_by_seat.get(seat_no) != accession:
                raise DomainError(
                    409,
                    "Checkpoint seat plan no longer matches the source; rebuild the review batch",
                )

        pending = [plan for plan in allocation.plans if plan.seat_no not in claimed_seats]
        seat_chunk: list[dict[str, Any]] = []
        seat_chunks_done = 0
        last_seat = int(batch["seat_count"] or 0)
        for plan in pending:
            seat_chunk.append(_item_params(batch_no, plan))
            last_seat = plan.seat_no
            if len(seat_chunk) >= SEAT_CHUNK:
                with conn.cursor() as cursor:
                    cursor.executemany(ITEM_INSERT_SQL, seat_chunk)
                conn.commit()
                seat_chunks_done += 1
                conn.execute(
                    "UPDATE review_batches SET seat_count=%s, updated_at=now() "
                    "WHERE batch_no=%s",
                    (last_seat, batch_no),
                )
                conn.commit()
                seat_chunk = []
                if interrupt_after_seat_chunks and seat_chunks_done >= interrupt_after_seat_chunks:
                    conn.execute(
                        "UPDATE review_batches SET status='interrupted', "
                        "stage='claim_seats', updated_at=now() WHERE batch_no=%s",
                        (batch_no,),
                    )
                    conn.commit()
                    raise ReviewInterrupted(
                        batch_no, "claim_seats", processed, last_seat
                    )

        if seat_chunk:
            with conn.cursor() as cursor:
                cursor.executemany(ITEM_INSERT_SQL, seat_chunk)
            conn.commit()
            conn.execute(
                "UPDATE review_batches SET seat_count=%s, updated_at=now() "
                "WHERE batch_no=%s",
                (last_seat if pending else len(allocation.plans), batch_no),
            )
            conn.commit()

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        view = batch_view(conn, batch_no)
        conn.execute(
            """
            UPDATE review_batches SET
                status='completed', stage='done', seat_count=%s,
                checklist=%s, elapsed_ms=%s, completed_at=now(), updated_at=now()
            WHERE batch_no=%s
            """,
            (len(view["checklist"]), Jsonb(_jsonable(view)), elapsed_ms, batch_no),
        )
        conn.commit()
        return batch_view(conn, batch_no)
    except ReviewInterrupted:
        raise
    except Exception:
        try:
            conn.rollback()
            conn.execute(
                "UPDATE review_batches SET status='failed', updated_at=now() "
                "WHERE batch_no=%s AND status NOT IN ('completed')",
                (batch_no,),
            )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        if lock_acquired:
            try:
                conn.execute(
                    "SELECT pg_advisory_unlock(hashtext(%s)::bigint)",
                    (f"{LOCK_NAMESPACE}:{batch_no}",),
                )
            except Exception:
                pass
        conn.close()
