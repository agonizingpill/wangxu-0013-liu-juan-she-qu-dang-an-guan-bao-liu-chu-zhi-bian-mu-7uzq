"""Pure policy checks: permanent protection, series cap, determinism, timing."""
import time

from domain.review_selection import (
    DEFAULT_SEATS,
    Candidate,
    allocate,
    series_cap_for,
)


def _candidate(
    accession: str,
    series: str,
    *,
    category: str | None = "short",
    score: float = 0.5,
    lines: tuple[str, ...] = ("摘要行",),
) -> Candidate:
    return Candidate(
        accession=accession,
        series_code=series,
        description="",
        risk_lines=lines,
        clean_summary="，".join(lines),
        category=category,
        risk_score=score,
    )


def _scenario_120() -> list[Candidate]:
    """Mirror the work-order mix: 88 busy event boxes with long activity text
    and a realistic risk-score spread (some carry scan risk phrases), 8 short
    permanent cards, 14 device boxes and 10 mixed boxes = 120 candidates."""
    candidates: list[Candidate] = []
    for i in range(1, 89):  # busy series; scores span low..high deterministically
        candidates.append(_candidate(
            f"RV-{i:03d}", "RV-EVENT", category="short",
            score=round(0.25 + ((i * 13) % 60) / 100, 6),
            lines=tuple(f"活动说明长句编号{k}" for k in range(6)),
        ))
    for j, i in enumerate(range(89, 97)):  # short permanent cards, tiny scores
        candidates.append(_candidate(
            f"RV-{i:03d}", "RV-FOUND", category="permanent",
            score=0.05 + j / 1000,
            lines=("创馆章程", "建馆决议", "捐赠名录"),
        ))
    for i in range(97, 111):
        candidates.append(_candidate(f"RV-{i:03d}", "RV-DEVICE", category="extended",
                                     score=0.3 + (i % 5) / 100))
    for i in range(111, 121):
        candidates.append(_candidate(f"RV-{i:03d}", "RV-ARCH", category="short",
                                     score=0.4 + (i % 7) / 100))
    return candidates


def test_default_cap_is_half_seats():
    assert series_cap_for(20, None) == 10
    assert series_cap_for(20, 6) == 6


def test_allocation_fills_exactly_twenty_unique_seats():
    allocation = allocate(_scenario_120(), seats=20)
    assert len(allocation.plans) == 20
    accessions = [plan.accession for plan in allocation.plans]
    assert len(set(accessions)) == 20
    assert [plan.seat_no for plan in allocation.plans] == list(range(1, 21))


def test_short_permanent_cards_are_all_protected_despite_low_score_and_length():
    candidates = _scenario_120()
    allocation = allocate(candidates, seats=20)
    selected = {plan.accession for plan in allocation.plans}
    permanent = {c.accession for c in candidates if c.category == "permanent"}
    assert permanent == {f"RV-{i:03d}" for i in range(89, 97)}
    assert permanent.issubset(selected)
    protected = [p for p in allocation.plans if p.reason == "permanent_protected"]
    assert {p.accession for p in protected} == permanent


def test_busy_series_cannot_fill_all_seats():
    allocation = allocate(_scenario_120(), seats=20)
    event_seats = sum(1 for p in allocation.plans if p.series_code == "RV-EVENT")
    assert event_seats <= allocation.series_cap == 10
    assert event_seats < 20
    # Other series are represented alongside the busy one.
    represented = {p.series_code for p in allocation.plans}
    assert {"RV-FOUND", "RV-EVENT"} <= represented


def test_series_cap_is_configurable_and_respected_when_seats_fit():
    # cap=8 with four series can still cover all 20 seats under the cap.
    allocation = allocate(_scenario_120(), seats=20, max_per_series=8)
    counts: dict[str, int] = {}
    for plan in allocation.plans:
        counts[plan.series_code] = counts.get(plan.series_code, 0) + 1
    assert len(allocation.plans) == 20
    assert max(counts.values()) <= 8


def test_tight_cap_limits_general_fill_while_permanent_stays_protected():
    # cap=4: the eight permanent cards are admitted through the protected lane
    # (their series count may exceed the cap); ordinary fills stay at/under cap.
    allocation = allocate(_scenario_120(), seats=20, max_per_series=4)
    assert len(allocation.plans) == 20
    permanent = [p for p in allocation.plans if p.category == "permanent"]
    assert {p.accession for p in permanent} == {f"RV-{i:03d}" for i in range(89, 97)}
    general_counts: dict[str, int] = {}
    for plan in allocation.plans:
        if plan.category != "permanent":
            general_counts[plan.series_code] = general_counts.get(plan.series_code, 0) + 1
    assert max(general_counts.values()) <= 4


def test_permanent_guarantee_bypasses_series_cap():
    candidates = [
        _candidate(f"P-{i:02d}", "PERM-SERIES", category="permanent", score=0.01 * i)
        for i in range(1, 13)
    ] + [_candidate(f"B-{i:02d}", "BUSY-SERIES", category="short", score=0.9)
         for i in range(1, 30)]
    allocation = allocate(candidates, seats=20, max_per_series=5)
    selected_permanent = {p.accession for p in allocation.plans if p.category == "permanent"}
    # All 12 permanent cards are protected even though their series cap is 5.
    assert selected_permanent == {f"P-{i:02d}" for i in range(1, 13)}
    assert len(allocation.plans) == 20


def test_deterministic_selection_across_runs():
    first = allocate(_scenario_120(), seats=20)
    second = allocate(_scenario_120(), seats=20)
    assert [p.accession for p in first.plans] == [p.accession for p in second.plans]
    assert [p.seat_no for p in first.plans] == [p.seat_no for p in second.plans]


def test_tie_break_is_accession_order():
    candidates = [
        _candidate("ZZZ-1", "S1", score=0.5),
        _candidate("AAA-2", "S1", score=0.5),
        _candidate("MMM-3", "S2", score=0.5),
    ]
    allocation = allocate(candidates, seats=20)
    ranked_order = [p.accession for p in allocation.plans]
    # Permanent lane empty; risk ranking ties broken by accession.
    assert ranked_order[:3] == ["AAA-2", "MMM-3", "ZZZ-1"]


def test_single_series_backfill_relaxes_cap_to_use_seats():
    candidates = [_candidate(f"B-{i:02d}", "ONLY", score=i / 100) for i in range(1, 31)]
    allocation = allocate(candidates, seats=20, max_per_series=5)
    assert len(allocation.plans) == 20
    assert allocation.series_counts["ONLY"] == 20
    assert any(p.reason == "risk_ranked_cap_relaxed" for p in allocation.plans)


def test_fewer_candidates_than_seats_selects_all():
    candidates = [_candidate("A-1", "S1"), _candidate("A-2", "S2")]
    allocation = allocate(candidates, seats=20)
    assert len(allocation.plans) == 2


def test_risk_lines_are_carried_in_original_order_to_seat_plan():
    lines = ("低优先", "火灾隐患", "消防通道堵塞")
    candidates = [_candidate("A-1", "S1", category="permanent", score=0.1, lines=lines)]
    plan = allocate(candidates, seats=20).plans[0]
    assert plan.risk_lines == lines


def test_full_batch_policy_well_under_8_seconds():
    candidates = _scenario_120()
    started = time.perf_counter()
    for _ in range(100):
        allocate(candidates, seats=DEFAULT_SEATS)
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert elapsed_ms / 100 < 8000  # per allocation call budget
