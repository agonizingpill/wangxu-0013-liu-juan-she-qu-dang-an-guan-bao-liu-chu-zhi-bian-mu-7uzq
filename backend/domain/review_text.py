"""Normalize scanned review summaries without disturbing risk order.

Year-end intake summaries carry two scan artifacts called out by the desk:

* a scan can copy the same sentence twice (same line, adjacent sentence, or
  repeated clause / keyword group);
* a shorthand card may contain only one line and must survive unchanged in
  substance.

The normalization is intentionally order-preserving: units are emitted in
first-occurrence order, so the box's recorded risk ordering is never sorted,
reordered, or truncated by dedup.  Nothing here filters by minimum length
or line count -- a one-line card always yields its single unit.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from unicodedata import normalize

# Boundaries between risk units: physical line breaks, whitespace runs and
# Chinese/English sentence or clause punctuation.  Splitting at clause
# punctuation lets an exact repeated clause be removed even when the scan
# never wrote a sentence terminator between the copies.
_BOUNDARY_RE = re.compile(r"[\s。．\.！!？?；;，,、：:]+")
_WS_RE = re.compile(r"\s+")
_EDGE_PUNCT = "。．.！!？?；;，,、：:（）()【】[]「」『』\"'“”‘’-—…·~～"

# A back-to-back verbatim double with no separator at all (e.g.
# "消防通道堆物消防通道堆物") is collapsed only when both halves are exactly
# equal and long enough to be a real phrase.
_MIN_DOUBLE_HALF = 4


def nfkc(text: str) -> str:
    return normalize("NFKC", text or "")


def unit_key(unit: str) -> str:
    """Stable identity key for a risk unit.

    NFKC plus case folding makes full-width/half-width and ASCII case variants
    compare equal; surrounding transcription punctuation and spacing are
    ignored so two copies that differ only at the edges still deduplicate.
    """
    key = nfkc(unit).casefold()
    key = _WS_RE.sub(" ", key).strip()
    return key.strip(_EDGE_PUNCT).strip()


def collapse_verbatim_double(unit: str) -> str:
    """Collapse a no-separator ``SS`` unit to its first half.

    Comparison uses NFKC-compacted forms (so full-width copies match), while
    the returned text keeps the original transcription glyphs where lengths
    align.
    """
    raw_compact = _WS_RE.sub("", unit)
    compact = _WS_RE.sub("", nfkc(unit)).strip(_EDGE_PUNCT)
    size = len(compact)
    if size >= _MIN_DOUBLE_HALF * 2 and size % 2 == 0:
        half = size // 2
        if compact[:half] == compact[half:]:
            if len(raw_compact) == len(_WS_RE.sub("", nfkc(unit))):
                return raw_compact[: len(raw_compact) // 2]
            return compact[:half]
    return unit.strip()


def source_lines(text: str) -> list[str]:
    """Physical non-empty lines of the scan card (original glyphs preserved)."""
    return [line.strip() for line in (text or "").splitlines() if line.strip()]


@dataclass(frozen=True)
class NormalizedSummary:
    raw: str
    #: Distinct risk units in their original first-occurrence order.
    risk_lines: tuple[str, ...]
    #: Canonical reconstructed summary used in the checklist.
    clean_summary: str
    #: Number of physical lines on the source card.
    source_line_count: int
    #: How many duplicate units were removed by stable dedup.
    duplicate_removed: int
    #: Whether a no-separator whole-unit ``SS`` copy was collapsed.
    doubled_collapsed: bool
    #: True for a shorthand card that had exactly one physical line.
    single_line: bool

    @property
    def unit_count(self) -> int:
        return len(self.risk_lines)


def normalize_summary(text: str) -> NormalizedSummary:
    """Return the deduplicated, order-preserving view of one box summary."""
    raw = text or ""
    lines = source_lines(raw)

    # Split first on boundaries in the ORIGINAL text so displayed risk lines
    # keep the scan's own glyphs; identity comparison later applies NFKC.
    units: list[str] = []
    doubled_collapsed = False
    for line in lines:
        for part in _BOUNDARY_RE.split(line):
            part = part.strip()
            if not part:
                continue
            collapsed = collapse_verbatim_double(part)
            if collapsed != part:
                doubled_collapsed = True
                part = collapsed.strip()
            units.append(part)

    kept: list[str] = []
    seen: set[str] = set()
    duplicate_removed = 0
    for unit in units:
        key = unit_key(unit)
        if not key:
            continue
        if key in seen:
            duplicate_removed += 1
            continue
        seen.add(key)
        kept.append(unit)

    return NormalizedSummary(
        raw=raw,
        risk_lines=tuple(kept),
        clean_summary="，".join(kept),
        source_line_count=len(lines),
        duplicate_removed=duplicate_removed,
        doubled_collapsed=doubled_collapsed,
        single_line=len(lines) == 1,
    )
