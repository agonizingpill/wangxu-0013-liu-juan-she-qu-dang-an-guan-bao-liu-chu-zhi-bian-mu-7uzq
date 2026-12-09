"""Deterministic risk scoring and the 20-seat allocation policy.

The selection rules from the year-end work order are enforced here as pure
functions so they can be tested without a database:

1. Score is length-independent.  A long activity description never gains
   score from its length or number of words; evidence comes from the existing
   assessment (confidence / matched terms), risk vocabulary in the box's own
   ordered risk lines, active retention orders and signed-handoff context.
2. Permanent-category boxes enter through a protected lane before ordinary
   risk ranking, so a short permanent card cannot be squeezed out by a long
   activity blurb.
3. Each series is capped (default half the seats) so a busy series cannot
   occupy every seat while other series wait.  The cap is relaxed only in a
   final backfill when seats would otherwise go unused (e.g. a single-series
   intake).
4. Every ordering is deterministic: risk score descending, accession
   ascending.  Intra-box risk-line order is never touched here -- it is
   preserved by ``review_text.normalize_summary``.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from domain.retention_policy import MIN_CONFIDENCE

DEFAULT_SEATS = 20
#: Default per-series cap is half the seat count (20 -> 10): a busy series may
#: take at most half the roster while other series keep representation.
DEFAULT_SERIES_CAP_SHARE = 0.5

PERMANENT = "permanent"

#: Risk vocabulary used only as bounded evidence signals; hits never depend on
#: summary length.
RISK_TERMS: tuple[str, ...] = (
    "消防", "火灾", "火险", "起火", "通道", "出口", "安全出口", "堆物", "占用", "堵塞",
    "霉变", "发霉", "受潮", "潮湿", "虫蛀", "鼠害", "白蚁", "水浸", "漏水", "渗水",
    "坍塌", "损毁", "损坏", "破损", "丢失", "遗失", "被盗", "失窃", "泄露", "泄漏",
    "污染", "争议", "纠纷", "诉讼", "投诉", "事故", "应急", "隐患", "整改", "过期",
    "违规", "查封", "冻结", "电线", "燃气", "危化", "门禁", "监控",
)

REASON_PERMANENT = "permanent_protected"
REASON_RISK = "risk_ranked"
REASON_CAP_RELAXED = "risk_ranked_cap_relaxed"


@dataclass
class Candidate:
    accession: str
    series_code: str
    description: str
    risk_lines: tuple[str, ...]
    clean_summary: str
    category: str | None = None
    confidence: float | None = None
    matched_terms: int | None = None
    hold_nos: tuple[str, ...] = ()
    signed_manifest: str | None = None
    duplicate_removed: int = 0
    doubled_collapsed: bool = False
    single_line: bool = False
    risk_score: float = 0.0
    risk_signals: tuple[str, ...] = field(default_factory=tuple)
    risk_rank: int = 0


@dataclass(frozen=True)
class SeatPlan:
    seat_no: int
    accession: str
    series_code: str
    category: str | None
    risk_score: float
    risk_rank: int
    reason: str
    risk_lines: tuple[str, ...]
    clean_summary: str
    duplicate_removed: int
    doubled_collapsed: bool
    single_line: bool
    risk_signals: tuple[str, ...]
    hold_nos: tuple[str, ...]
    signed_manifest: str | None


@dataclass(frozen=True)
class Allocation:
    plans: tuple[SeatPlan, ...]
    seat_limit: int
    series_cap: int
    series_counts: dict[str, int]
    total_candidates: int


def series_cap_for(seats: int, max_per_series: int | None) -> int:
    seats = max(1, int(seats))
    if max_per_series is not None:
        return max(1, int(max_per_series))
    return max(1, -(-seats // 2))  # ceil(seats / 2)


def compute_risk_score(
    *,
    category: str | None,
    confidence: float | None,
    matched_terms: int | None,
    risk_lines: tuple[str, ...] | list[str],
    hold_nos: tuple[str, ...] | list[str],
    signed_manifest: str | None,
) -> tuple[float, tuple[str, ...]]:
    """Return a bounded [0, 1] risk score and human-readable evidence signals."""
    score = 0.0
    signals: list[str] = []

    if confidence is not None:
        score += 0.40 * (1.0 - float(confidence))
        if confidence < MIN_CONFIDENCE:
            score += 0.15
            signals.append("low_confidence")
    else:
        # No assessment row yet: treat evidence as neutral-weak, not as zero
        # content; text signals and holds still decide ordering.
        score += 0.20
        signals.append("no_assessment")

    if matched_terms == 0:
        score += 0.20
        signals.append("zero_matched_terms")
    elif matched_terms is not None and matched_terms < 3:
        score += 0.05
        signals.append("few_matched_terms")

    text = "\n".join(risk_lines)
    hits = sorted({term for term in RISK_TERMS if term in text})
    if hits:
        score += min(0.30, 0.06 * len(hits))
        signals.append("risk_terms:" + ",".join(hits))

    if hold_nos:
        score += 0.20
        signals.append("active_retention_hold")

    if signed_manifest:
        # Already handed off: still reviewable as a custody cross-check, but it
        # is not an open disposition risk.
        score += 0.05
        signals.append("signed_handoff")

    if category == PERMANENT:
        # Permanent custody is inherently high-priority review content.  This
        # small floor does not replace the protected lane; it keeps ordering
        # sensible inside the permanent lane.
        score += 0.10
        signals.append("permanent_custody")

    return round(min(1.0, max(0.0, score)), 6), tuple(signals)


def rank_candidates(candidates: list[Candidate] | tuple[Candidate, ...]) -> list[Candidate]:
    """Assign deterministic global risk ranks and return the ranked list."""
    ranked = sorted(candidates, key=lambda c: (-c.risk_score, c.accession))
    for index, candidate in enumerate(ranked, start=1):
        candidate.risk_rank = index
    return ranked


def allocate(
    candidates: list[Candidate] | tuple[Candidate, ...],
    *,
    seats: int = DEFAULT_SEATS,
    max_per_series: int | None = None,
) -> Allocation:
    """Select exactly ``min(seats, len(candidates))`` seats under the policy."""
    seat_limit = max(1, int(seats))
    cap = series_cap_for(seat_limit, max_per_series)
    ranked = rank_candidates(list(candidates))

    chosen: list[Candidate] = []
    reasons: dict[str, str] = {}
    counts: Counter[str] = Counter()
    picked: set[str] = set()

    def admit(candidate: Candidate, reason: str) -> None:
        chosen.append(candidate)
        picked.add(candidate.accession)
        counts[candidate.series_code] += 1
        reasons[candidate.accession] = reason

    # Lane 1 -- permanent protection, in risk order.  Runs before any
    # length-driven or activity-driven competition and is not bounded by the
    # series cap: a permanent card must never be displaced by a busy series,
    # however short the card or long the activity blurb.
    for candidate in ranked:
        if len(chosen) >= seat_limit:
            break
        if candidate.category == PERMANENT:
            admit(candidate, REASON_PERMANENT)

    # Lane 2 -- ordinary risk ranking with the per-series diversity cap.
    for candidate in ranked:
        if len(chosen) >= seat_limit:
            break
        if candidate.accession in picked:
            continue
        if counts[candidate.series_code] >= cap:
            continue
        admit(candidate, REASON_RISK)

    # Lane 3 -- backfill: relax the cap only for otherwise-unused seats.
    if len(chosen) < seat_limit:
        for candidate in ranked:
            if len(chosen) >= seat_limit:
                break
            if candidate.accession not in picked:
                admit(candidate, REASON_CAP_RELAXED)

    plans = tuple(
        SeatPlan(
            seat_no=seat_no,
            accession=candidate.accession,
            series_code=candidate.series_code,
            category=candidate.category,
            risk_score=candidate.risk_score,
            risk_rank=candidate.risk_rank,
            reason=reasons[candidate.accession],
            risk_lines=candidate.risk_lines,
            clean_summary=candidate.clean_summary,
            duplicate_removed=candidate.duplicate_removed,
            doubled_collapsed=candidate.doubled_collapsed,
            single_line=candidate.single_line,
            risk_signals=candidate.risk_signals,
            hold_nos=candidate.hold_nos,
            signed_manifest=candidate.signed_manifest,
        )
        for seat_no, candidate in enumerate(chosen, start=1)
    )
    return Allocation(
        plans=plans,
        seat_limit=seat_limit,
        series_cap=cap,
        series_counts=dict(counts),
        total_candidates=len(ranked),
    )
