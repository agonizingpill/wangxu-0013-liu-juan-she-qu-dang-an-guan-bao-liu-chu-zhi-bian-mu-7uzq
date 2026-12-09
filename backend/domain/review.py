"""Public facade for the year-end review roster feature.

The implementation lives in :mod:`domain.review_text` (scan normalization),
:mod:`domain.review_selection` (scoring and seat allocation) and
:mod:`domain.review_batch` (durable checkpointed orchestration).  Importing
from ``domain.review`` gives callers (scripts, tests, external verifiers) a
single stable entry point.
"""
from domain.review_batch import (
    ReviewInterrupted,
    batch_view,
    build_year_end_checklist,
    create_batch_row,
    default_batch_no,
    list_batches,
    reset_batch,
    run_batch,
)
from domain.review_selection import (
    DEFAULT_SEATS,
    Allocation,
    Candidate,
    SeatPlan,
    allocate,
    compute_risk_score,
    rank_candidates,
    series_cap_for,
)
from domain.review_text import NormalizedSummary, normalize_summary

__all__ = [
    "ReviewInterrupted",
    "NormalizedSummary",
    "Candidate",
    "SeatPlan",
    "Allocation",
    "DEFAULT_SEATS",
    "normalize_summary",
    "compute_risk_score",
    "rank_candidates",
    "series_cap_for",
    "allocate",
    "build_year_end_checklist",
    "run_batch",
    "create_batch_row",
    "reset_batch",
    "batch_view",
    "list_batches",
    "default_batch_no",
]
