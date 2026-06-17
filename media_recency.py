"""Shared recency rules for story media (videos + photos).

All fetchers use the same window: content from the last ``MEDIA_MAX_AGE_YEARS``
years (currently 2018+). When no date is available, sources may still allow the
file (``unknown_ok=True``) rather than discard potentially useful media.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

MEDIA_MAX_AGE_YEARS = 8


def min_media_year() -> int:
    return datetime.now(timezone.utc).year - MEDIA_MAX_AGE_YEARS


def extract_years(text: str) -> list[int]:
    return [int(y) for y in re.findall(r"\b(20\d{2})\b", text or "")]


def best_recent_year(text: str) -> int | None:
    """Best plausible year mentioned in ``text`` within the allowed window."""

    years = extract_years(text)
    if not years:
        return None
    now = datetime.now(timezone.utc).year
    plausible = [y for y in years if min_media_year() <= y <= now + 1]
    return max(plausible) if plausible else None


def is_recent_year(year: int | None, *, unknown_ok: bool = True) -> bool:
    if year is None:
        return unknown_ok
    return year >= min_media_year()


def is_recent_text(text: str, *, unknown_ok: bool = True) -> bool:
    year = best_recent_year(text)
    if year is None:
        return unknown_ok
    return year >= min_media_year()


def is_recent_path(path: Path | str, *, unknown_ok: bool = True) -> bool:
    return is_recent_text(Path(path).stem.replace("-", " ").replace("_", " "), unknown_ok=unknown_ok)


def recency_bonus(text: str) -> float:
    """Score boost for newer content (0.0–2.0)."""

    year = best_recent_year(text)
    if year is None:
        return 0.0
    return min(2.0, (year - min_media_year()) / 4.0)
