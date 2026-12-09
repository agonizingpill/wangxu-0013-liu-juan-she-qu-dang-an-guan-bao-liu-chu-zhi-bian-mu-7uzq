"""Database-backed checks for the durable review batch.

These tests run against the PostgreSQL configured by DATABASE_URL and skip
automatically when no database is reachable.  They exercise the real runner
(committed checkpoints, advisory lock, unique seat constraints) and the real
120-box scenario seeder with the scikit-learn assessment entry.
"""
from __future__ import annotations

import threading
import time

import pytest

from core.db import transaction
from core.errors import DomainError
from domain.review import (
    ReviewInterrupted,
    build_year_end_checklist,
    create_batch_row,
    run_batch,
)
from domain.review_text import normalize_summary
from scripts.seed_review_scenario import RV_SERIES, install_scenario

RV_SCOPE = list(RV_SERIES)


def _disposition_snapshot(conn):
    manifests = conn.execute(
        "SELECT manifest_no, series_code, dispatch_ref, signed_by, signed_at "
        "FROM disposition_manifests ORDER BY manifest_no"
    ).fetchall()
    lines = conn.execute(
        "SELECT manifest_no, series_code, accession, proposal_id, seal "
        "FROM disposition_manifest_lines ORDER BY accession"
    ).fetchall()
    return [dict(row) for row in manifests], [dict(row) for row in lines]


def _assert_roster_invariants(view, *, expected_seats=20, series_cap=10):
    checklist = view["checklist"]
    assert view["status"] == "completed"
    assert len(checklist) == expected_seats
    accessions = [item["accession"] for item in checklist]
    assert len(set(accessions)) == expected_seats  # no duplicate occupation
    assert [item["seat_no"] for item in checklist] == list(range(1, expected_seats + 1))
    counts: dict[str, int] = {}
    for item in checklist:
        counts[item["series_code"]] = counts.get(item["series_code"], 0) + 1
    assert max(counts.values()) <= series_cap
    assert counts.get("RV-EVENT", 0) < expected_seats  # busy series never fills all
    return counts


def test_end_to_end_120_scenario_policy_timing_and_handoff_safety(clean_db):
    with transaction() as conn:
        counts = install_scenario(conn, assess=True)
        before_manifests, before_lines = _disposition_snapshot(conn)
    assert counts["boxes"] == 120
    assert counts["assessments"] == 120

    started = time.perf_counter()
    view = build_year_end_checklist(
        batch_no="RB-IT-FULL", seats=20, series_scope=RV_SCOPE, actor="pytest",
    )
    wall_ms = (time.perf_counter() - started) * 1000

    counts_by_series = _assert_roster_invariants(view)
    assert wall_ms < 8000, f"batch took {wall_ms:.0f} ms"
    assert view["elapsed_ms"] is not None and view["elapsed_ms"] < 8000
    assert counts_by_series["RV-FOUND"] == 8  # all short permanent cards seated

    # Every box the existing assessment entry labels permanent is protected.
    with transaction() as conn:
        permanent = {
            row["accession"] for row in conn.execute(
                "SELECT DISTINCT ON (accession) accession, category "
                "FROM catalog_assessments WHERE accession LIKE 'RV-%' AND category='permanent' "
                "ORDER BY accession, assessed_at DESC, id DESC"
            ).fetchall()
        }
        selected = {item["accession"] for item in view["checklist"]}
        assert permanent <= selected

        # Scan artifacts were deduplicated durably and order preserved.
        for accession, expected_dup in {
            "RV-003": 2, "RV-005": 1, "RV-019": 1, "RV-096": 2, "RV-105": 2,
        }.items():
            row = conn.execute(
                "SELECT duplicate_removed, risk_lines, clean_summary "
                "FROM review_candidates WHERE batch_no=%s AND accession=%s",
                ("RB-IT-FULL", accession),
            ).fetchone()
            assert row["duplicate_removed"] == expected_dup, accession
            raw = conn.execute(
                "SELECT description FROM archive_boxes WHERE accession=%s", (accession,)
            ).fetchone()["description"]
            assert list(row["risk_lines"]) == list(normalize_summary(raw).risk_lines)

        # Already-signed handoff coverage is read-only: rows are byte-for-byte
        # the same after generation.
        after_manifests, after_lines = _disposition_snapshot(conn)
    assert after_manifests == before_manifests
    assert after_lines == before_lines

    # The two signed boxes carry their handoff reference when reviewed.
    signed_items = {
        item["accession"]: item for item in view["checklist"] if item["signed_handoff"]
    }
    for accession in ("RV-119", "RV-120"):
        if accession in signed_items:
            assert signed_items[accession]["manifest_no"] == "RV-MF-2026-01"


def test_resume_after_scoring_checkpoint_does_not_duplicate_seats(clean_db):
    with transaction() as conn:
        install_scenario(conn, assess=True)
        before_manifests, before_lines = _disposition_snapshot(conn)

    with pytest.raises(ReviewInterrupted) as excinfo:
        build_year_end_checklist(
            batch_no="RB-IT-RESUME", seats=20, series_scope=RV_SCOPE,
            interrupt_after_chunks=2,
        )
    assert excinfo.value.processed_count == 40
    assert excinfo.value.stage == "normalize_score"

    with transaction() as conn:
        state = conn.execute(
            "SELECT status, processed_count FROM review_batches WHERE batch_no='RB-IT-RESUME'"
        ).fetchone()
        assert state["status"] == "interrupted"
        assert state["processed_count"] == 40
        assert conn.execute(
            "SELECT count(*) AS n FROM review_candidates WHERE batch_no='RB-IT-RESUME'"
        ).fetchone()["n"] == 40
        assert conn.execute(
            "SELECT count(*) AS n FROM review_batch_items WHERE batch_no='RB-IT-RESUME'"
        ).fetchone()["n"] == 0

    # Resume with the same key: continues from offset 40 and claims once.
    view = build_year_end_checklist(
        batch_no="RB-IT-RESUME", seats=20, series_scope=RV_SCOPE,
    )
    _assert_roster_invariants(view)
    with transaction() as conn:
        state = conn.execute(
            "SELECT status, processed_count, seat_count FROM review_batches "
            "WHERE batch_no='RB-IT-RESUME'"
        ).fetchone()
        assert state["status"] == "completed"
        assert state["processed_count"] == 120
        assert state["seat_count"] == 20
        after_manifests, after_lines = _disposition_snapshot(conn)
    assert after_manifests == before_manifests
    assert after_lines == before_lines


def _seed_small_dataset(conn, n: int = 25) -> None:
    conn.execute(
        "INSERT INTO record_series (code,title,custodian) VALUES "
        "('T-S1','测试系列甲','测试组'),('T-S2','测试系列乙','测试组'),"
        "('T-S3','测试系列丙','测试组') ON CONFLICT (code) DO NOTHING"
    )
    rows = [
        (f"T-{i:03d}", "T-S1" if i <= 10 else ("T-S2" if i <= 20 else "T-S3"),
         f"测试摘要第{i:03d}号 风险条目 有序记录", f"T-SEAL-{i:03d}", f"测试架-{i:03d}")
        for i in range(1, n + 1)
    ]
    with conn.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO archive_boxes "
            "(accession,series_code,description,closed_on,seal,shelf) "
            "VALUES (%s,%s,%s,'2019-01-01',%s,%s) ON CONFLICT (accession) DO NOTHING",
            rows,
        )


def test_resume_after_seat_claim_chunk_keeps_seat_mapping(clean_db):
    with transaction() as conn:
        _seed_small_dataset(conn, 25)

    with transaction() as conn:
        create_batch_row(conn, batch_no="RB-IT-SEATS", seats=20, actor="pytest")

    with pytest.raises(ReviewInterrupted) as excinfo:
        run_batch("RB-IT-SEATS", interrupt_after_seat_chunks=1)
    assert excinfo.value.stage == "claim_seats"
    assert excinfo.value.seat_count == 5

    with transaction() as conn:
        first_five = {
            row["seat_no"]: row["accession"]
            for row in conn.execute(
                "SELECT seat_no, accession FROM review_batch_items "
                "WHERE batch_no='RB-IT-SEATS' ORDER BY seat_no"
            ).fetchall()
        }
    assert sorted(first_five) == [1, 2, 3, 4, 5]

    view = run_batch("RB-IT-SEATS")
    checklist = view["checklist"]
    assert len(checklist) == 20
    final_map = {item["seat_no"]: item["accession"] for item in checklist}
    for seat_no, accession in first_five.items():
        assert final_map[seat_no] == accession  # claimed seats never move


def test_resume_detects_seat_plan_drift_and_keeps_checkpoint(clean_db):
    with transaction() as conn:
        _seed_small_dataset(conn, 25)
        create_batch_row(conn, batch_no="RB-IT-DRIFT", seats=20, actor="pytest")

    with pytest.raises(ReviewInterrupted):
        run_batch("RB-IT-DRIFT", interrupt_after_seat_chunks=1)
    with transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM review_batch_items WHERE batch_no='RB-IT-DRIFT'"
        ).fetchone()["n"] == 5
        # Change one unclaimed candidate's score so the deterministic plan shifts.
        conn.execute(
            "UPDATE review_candidates SET risk_score=0.999 WHERE accession='T-006'"
        )

    with pytest.raises(DomainError) as excinfo:
        run_batch("RB-IT-DRIFT")
    assert excinfo.value.status == 409

    with transaction() as conn:
        # The conflicting resume must not claim any extra seats.
        assert conn.execute(
            "SELECT count(*) AS n FROM review_batch_items WHERE batch_no='RB-IT-DRIFT'"
        ).fetchone()["n"] == 5


def test_concurrent_runners_never_double_claim(clean_db):
    with transaction() as conn:
        _seed_small_dataset(conn, 30)
        create_batch_row(conn, batch_no="RB-IT-CONC", seats=20, actor="pytest")

    outcomes: list[object] = []
    errors: list[BaseException] = []

    def worker():
        try:
            outcomes.append(run_batch("RB-IT-CONC"))
        except BaseException as exc:  # noqa: BLE001 - surface from the test
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], errors
    assert len(outcomes) == 2
    with transaction() as conn:
        row = conn.execute(
            "SELECT count(*) AS n, count(DISTINCT accession) AS d, "
            "count(DISTINCT seat_no) AS s FROM review_batch_items "
            "WHERE batch_no='RB-IT-CONC'"
        ).fetchone()
    assert row["n"] == 20
    assert row["d"] == 20
    assert row["s"] == 20


def test_completed_batch_is_idempotent_and_rebuild_only_touches_review_tables(clean_db):
    with transaction() as conn:
        install_scenario(conn, assess=True)
        before_manifests, before_lines = _disposition_snapshot(conn)

    first = build_year_end_checklist(
        batch_no="RB-IT-IDEM", seats=20, series_scope=RV_SCOPE,
    )
    first_members = [item["accession"] for item in first["checklist"]]

    # Re-running the same key returns the same roster without new rows.
    second = run_batch("RB-IT-IDEM")
    assert [item["accession"] for item in second["checklist"]] == first_members
    with transaction() as conn:
        assert conn.execute(
            "SELECT count(*) AS n FROM review_batch_items WHERE batch_no='RB-IT-IDEM'"
        ).fetchone()["n"] == 20

    # Rebuild rewinds only the batch's own rows and regenerates identically.
    rebuilt = build_year_end_checklist(
        batch_no="RB-IT-IDEM", seats=20, series_scope=RV_SCOPE, rebuild=True,
    )
    assert len(rebuilt["checklist"]) == 20
    assert {item["accession"] for item in rebuilt["checklist"]} == set(first_members)

    with transaction() as conn:
        after_manifests, after_lines = _disposition_snapshot(conn)
        # Review tables are scoped to the batch; no orphan rows from rebuild.
        orphan_candidates = conn.execute(
            "SELECT count(*) AS n FROM review_candidates c "
            "LEFT JOIN review_batches b ON b.batch_no=c.batch_no WHERE b.batch_no IS NULL"
        ).fetchone()["n"]
        orphan_items = conn.execute(
            "SELECT count(*) AS n FROM review_batch_items i "
            "LEFT JOIN review_batches b ON b.batch_no=i.batch_no WHERE b.batch_no IS NULL"
        ).fetchone()["n"]
    assert after_manifests == before_manifests
    assert after_lines == before_lines
    assert orphan_candidates == 0
    assert orphan_items == 0
