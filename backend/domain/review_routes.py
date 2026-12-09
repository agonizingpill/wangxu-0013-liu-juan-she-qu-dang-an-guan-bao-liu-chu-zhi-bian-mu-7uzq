"""Year-end review roster API: create, inspect and resume the 20-seat list.

The roster is generated from the existing assessment entry and runs
synchronously (120 boxes normalize and allocate in well under the 8-second
budget).  A repeated POST with the same ``batch_no`` is idempotent: a
completed batch is returned unchanged and an interrupted one resumes from its
committed checkpoint.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator

from core.access import allow
from core.db import transaction
from domain.review_batch import (
    batch_view,
    create_batch_row,
    default_batch_no,
    list_batches,
    reset_batch,
    run_batch,
)

Reference = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Z0-9-]{3,40}$")
]

router = APIRouter(tags=["Year-end review"])


class ReviewBatchRequest(BaseModel):
    batch_no: Reference | None = None
    seats: int = Field(default=20, ge=1, le=100)
    max_per_series: int | None = Field(default=None, ge=1, le=100)
    series: list[Reference] | None = Field(default=None)
    run: bool = Field(default=True, description="Run generation immediately")
    rebuild: bool = Field(default=False, description="Rebuild this batch from scratch")

    @model_validator(mode="before")
    @classmethod
    def accept_alternate_keys(cls, data):
        if isinstance(data, dict):
            data = dict(data)
            if "seats" not in data and "seat_limit" in data:
                data["seats"] = data["seat_limit"]
            if "series" not in data and "series_codes" in data:
                data["series"] = data["series_codes"]
        return data


def _create_or_run(body: ReviewBatchRequest, actor: str) -> JSONResponse:
    batch_no = body.batch_no or default_batch_no()
    created = False
    with transaction() as conn:
        existing = conn.execute(
            "SELECT batch_no FROM review_batches WHERE batch_no=%s", (batch_no,)
        ).fetchone()
        if existing is None:
            create_batch_row(
                conn,
                batch_no=batch_no,
                seats=body.seats,
                max_per_series=body.max_per_series,
                series_scope=body.series,
                actor=actor,
            )
            created = True
        elif body.rebuild:
            reset_batch(conn, batch_no)

    if not body.run:
        with transaction() as conn:
            view = batch_view(conn, batch_no)
        return JSONResponse(
            status_code=201 if created else 200, content=jsonable_encoder(view)
        )

    # run_batch is idempotent: a completed batch returns its checklist, an
    # interrupted one resumes from the committed checkpoint.
    view = run_batch(batch_no)
    return JSONResponse(
        status_code=201 if created else 200, content=jsonable_encoder(view)
    )


@router.post("/review-batches")
def create_review_batch(
    body: ReviewBatchRequest, actor=Depends(allow("operator", "admin"))
):
    return _create_or_run(body, actor["username"])


@router.post("/review/checklist")
def create_review_checklist(
    body: ReviewBatchRequest, actor=Depends(allow("operator", "admin"))
):
    """Convenience entry point for the year-end checklist one-shot."""
    return _create_or_run(body, actor["username"])


@router.get("/review-batches")
def get_review_batches(
    limit: int = Query(20, ge=1, le=100), _user=Depends(allow())
):
    with transaction() as conn:
        return {"batches": list_batches(conn, limit)}


@router.get("/review-batches/{batch_no}")
def get_review_batch(batch_no: str, _user=Depends(allow())):
    with transaction() as conn:
        return batch_view(conn, batch_no)


@router.get("/review-batches/{batch_no}/checklist")
def get_review_checklist(batch_no: str, _user=Depends(allow())):
    with transaction() as conn:
        view = batch_view(conn, batch_no)
    return {
        "batch_no": view["batch_no"],
        "year": view["year"],
        "status": view["status"],
        "seat_limit": view["seat_limit"],
        "max_per_series": view["max_per_series"],
        "total_candidates": view["total_count"],
        "elapsed_ms": view["elapsed_ms"],
        "completed_at": view["completed_at"],
        "checklist": view["checklist"],
    }


@router.post("/review-batches/{batch_no}/resume")
def resume_review_batch(batch_no: str, _actor=Depends(allow("operator", "admin"))):
    return run_batch(batch_no)


@router.post("/review-batches/{batch_no}/rebuild")
def rebuild_review_batch(
    batch_no: str, _actor=Depends(allow("operator", "admin"))
):
    with transaction() as conn:
        batch_view(conn, batch_no)  # 404 if unknown
        reset_batch(conn, batch_no)
    return run_batch(batch_no)
