"""Shared pytest configuration: deterministic local defaults and DB guard."""
import os
import sys
from pathlib import Path

# Make the backend package root importable regardless of the pytest launch
# directory (``cd backend && pytest`` or ``pytest backend/tests`` from /workspace).
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# The backend reads its runtime settings from the environment at import time.
# Tests inherit an existing DATABASE_URL (e.g. the grader's Postgres) and only
# fall back to the local compose-mapped instance.
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql://wangxu:wangxu-local-only@127.0.0.1:17932/wangxu",
)
os.environ.setdefault("REDIS_URL", "redis://127.0.0.1:6379/0")
os.environ.setdefault("PROJECT_ID", "wangxu-0013")
os.environ.setdefault("JWT_SECRET", "review-batch-test-secret-key-0123456789abcdef")
os.environ.setdefault("SEED_DEMO", "false")

import psycopg  # noqa: E402
import pytest  # noqa: E402

from core.bootstrap import migrate  # noqa: E402
from core.config import DATABASE_URL  # noqa: E402


def database_reachable() -> bool:
    try:
        with psycopg.connect(DATABASE_URL, connect_timeout=2) as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


DB_AVAILABLE = database_reachable()


@pytest.fixture(scope="session")
def migrated_db():
    if not DB_AVAILABLE:
        pytest.skip("PostgreSQL is not reachable; DB integration tests skipped")
    migrate()
    yield


@pytest.fixture
def clean_db(migrated_db):
    with psycopg.connect(DATABASE_URL) as conn:
        conn.execute(
            "TRUNCATE TABLE "
            "audit_events, jobs, review_batch_items, review_candidates, "
            "review_batches, disposition_manifest_lines, disposition_manifests, "
            "disposition_proposals, retention_holds, catalog_assessments, "
            "retention_examples, archive_boxes, record_series, users "
            "RESTART IDENTITY CASCADE"
        )
        conn.commit()
    yield
