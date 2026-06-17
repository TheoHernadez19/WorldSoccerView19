"""Fetch soccer-related video clips from the Internet Archive.

Uses the public Advanced Search and Metadata APIs (no API key required):

    https://archive.org/advancedsearch.php
    https://archive.org/metadata/{identifier}

Clips are cached under ``assets/archive/``.
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from story_media import StoryEntities

SEARCH_URL = "https://archive.org/advancedsearch.php"
METADATA_URL = "https://archive.org/metadata/{identifier}"
DOWNLOAD_URL = "https://archive.org/download/{identifier}/{filename}"

MIN_VIDEO_BYTES = 100_000
MAX_VIDEO_BYTES = 80_000_000
MAX_CLIP_SECONDS = 600.0
USER_AGENT = "WorldSoccerView/1.0 (local content bot; non-commercial)"

BASE_SEARCH_TERMS = (
    "soccer",
    "football",
    "world cup",
    "fifa",
    "argentina",
    "brazil",
    "england",
    "stadium",
    "supporters",
    "fans",
)

_WORLD_CUP_MARKERS = (
    "world cup",
    "worldcup",
    "fifa",
    "copa mundial",
    "mm-kisat",
    "mm kisat",
    "jalkapallon",
)

_STADIUM_MARKERS = ("stadium", "arena", "ground", "pitch")

_FAN_MARKERS = ("supporter", "supporters", "fans", "crowd", "ultras", "tifo")

_FOOTBALL_MARKERS = ("soccer", "football", "futbol", "voetbal", "jalkapallo")


def fetch_story_media(
    entities: StoryEntities,
    event_queries: list[str],
    out_dir: str | Path = "assets",
    *,
    max_videos: int = 4,
) -> list[Path]:
    """Search Internet Archive and download the best-matching MP4 clips."""

    archive_dir = Path(out_dir) / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    queries = build_archive_search_queries(entities, event_queries)
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for query in queries:
        if len(candidates) >= max_videos * 6:
            break
        time.sleep(0.35)
        for doc in _search_items(query, rows=8):
            identifier = str(doc.get("identifier", "")).strip()
            if not identifier or identifier in seen_ids:
                continue
            seen_ids.add(identifier)
            text = _doc_text(doc)
            tier, score = score_archive_relevance(text, entities)
            candidates.append(
                {
                    "identifier": identifier,
                    "title": str(doc.get("title", "")),
                    "description": str(doc.get("description", "")),
                    "query": query,
                    "tier": tier,
                    "score": score,
                }
            )

    candidates.sort(key=lambda item: (item["tier"], -item["score"]))
    results: list[Path] = []

    for item in candidates:
        if len(results) >= max_videos:
            break
        time.sleep(0.35)
        path = _download_best_mp4(item, archive_dir, entities)
        if path and path not in results:
            results.append(path)

    return results


def build_archive_search_queries(entities: StoryEntities, event_queries: list[str]) -> list[str]:
    """Build Internet Archive search phrases from story subjects + soccer base terms."""

    from story_media import PLAYER_COUNTRIES

    queries: list[str] = []
    ctx = entities.event_context or "World Cup"

    if entities.primary_player:
        player = entities.primary_player
        last = player.split()[-1]
        country = PLAYER_COUNTRIES.get(player, "")
        queries.extend(
            [
                f"{player} football",
                f"{player} {ctx}",
                f"{last} {ctx} football",
            ]
        )
        if country:
            queries.extend(
                [
                    f"{country} {ctx} football",
                    f"{country} national team football",
                    country.lower(),
                ]
            )

    for team in entities.teams[:3]:
        team_lower = team.lower()
        queries.extend(
            [
                f"{team} {ctx} football",
                f"{team_lower} world cup football",
                f"{team_lower} national team football",
                team_lower,
            ]
        )

    for query in event_queries[:6]:
        queries.append(query)

    for term in BASE_SEARCH_TERMS:
        queries.append(f"{term} {ctx}" if ctx else term)
        queries.append(term)

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        q = re.sub(r"\s+", " ", query).strip()
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        unique.append(q)
    return unique[:24]


def score_archive_relevance(text: str, entities: StoryEntities) -> tuple[int, float]:
    """Return ``(tier, score)`` where lower tier is better.

    Tiers:
        1 — World Cup relevance
        2 — National team relevance
        3 — Stadium footage
        4 — Fan footage
        5 — Generic football footage
    """

    from story_media import PLAYER_COUNTRIES

    lowered = text.lower()
    tier = 5
    score = 0.0

    if any(marker in lowered for marker in _WORLD_CUP_MARKERS):
        tier = 1
        score += 3.0

    team_terms: set[str] = {t.lower() for t in entities.teams}
    for player in entities.players:
        country = PLAYER_COUNTRIES.get(player, "")
        if country:
            team_terms.add(country.lower())
        for part in player.lower().split():
            if len(part) > 2:
                team_terms.add(part)
    for term in BASE_SEARCH_TERMS:
        if term in ("stadium", "supporters", "fans", "soccer", "football", "fifa", "world cup"):
            continue
        team_terms.add(term)

    if team_terms and any(term in lowered for term in team_terms):
        tier = min(tier, 2)
        score += 2.0

    if entities.primary_player:
        parts = [p.lower() for p in entities.primary_player.split()]
        if any(part in lowered for part in parts):
            score += 2.5

    if any(marker in lowered for marker in _STADIUM_MARKERS):
        tier = min(tier, 3)
        score += 1.5

    if any(marker in lowered for marker in _FAN_MARKERS):
        tier = min(tier, 4)
        score += 1.5

    if any(marker in lowered for marker in _FOOTBALL_MARKERS):
        score += 1.0

    for kw in entities.keywords():
        if len(kw) > 2 and kw in lowered:
            score += 0.5

    return tier, score


def list_cached_clips(out_dir: str | Path = "assets") -> list[Path]:
    archive_dir = Path(out_dir) / "archive"
    if not archive_dir.exists():
        return []
    clips: list[Path] = []
    for ext in ("*.mp4", "*.mov", "*.webm", "*.mkv"):
        clips.extend(sorted(archive_dir.glob(ext)))
    return clips


def _search_items(query: str, *, rows: int = 8) -> list[dict[str, Any]]:
    import requests

    search = f"{query} AND mediatype:movies"
    for attempt in range(3):
        try:
            resp = requests.get(
                SEARCH_URL,
                params={
                    "q": search,
                    "fl[]": ["identifier", "title", "description"],
                    "rows": rows,
                    "output": "json",
                },
                timeout=30,
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code != 200:
                return []
            docs = resp.json().get("response", {}).get("docs", [])
            return list(docs or [])
        except Exception:  # noqa: BLE001
            if attempt < 2:
                time.sleep(1.0)
                continue
            return []
    return []


def _download_best_mp4(item: dict[str, Any], out_dir: Path, entities: StoryEntities) -> Path | None:
    identifier = str(item.get("identifier", "")).strip()
    if not identifier:
        return None

    files = _item_mp4_files(identifier)
    if not files:
        return None

    text = _doc_text(item)
    ranked_files: list[tuple[tuple[int, float, float, int], dict[str, Any]]] = []
    for file_info in files:
        file_text = f"{text} {file_info.get('name', '')}"
        tier, score = score_archive_relevance(file_text, entities)
        length = _file_length(file_info)
        size = int(file_info.get("size") or 0)
        ranked_files.append(((tier, -score, length, size), file_info))

    ranked_files.sort(key=lambda pair: pair[0])
    for _, file_info in ranked_files:
        path = _download_mp4(identifier, file_info, item.get("query", ""), out_dir)
        if path:
            return path
    return None


def _item_mp4_files(identifier: str) -> list[dict[str, Any]]:
    import requests

    try:
        resp = requests.get(
            METADATA_URL.format(identifier=identifier),
            timeout=30,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code != 200:
            return []
        files = resp.json().get("files") or []
    except Exception:  # noqa: BLE001
        return []

    mp4s: list[dict[str, Any]] = []
    for file_info in files:
        name = str(file_info.get("name", ""))
        if not name.lower().endswith(".mp4"):
            continue
        size = int(file_info.get("size") or 0)
        if size < MIN_VIDEO_BYTES or size > MAX_VIDEO_BYTES:
            continue
        length = _file_length(file_info)
        if length > MAX_CLIP_SECONDS:
            continue
        mp4s.append(file_info)
    return mp4s


def _download_mp4(identifier: str, file_info: dict[str, Any], query: str, out_dir: Path) -> Path | None:
    filename = str(file_info.get("name", "")).strip()
    if not filename:
        return None

    dest = out_dir / f"archive-{_slug(query)}-{_slug(identifier, 20)}.mp4"
    if dest.exists() and dest.stat().st_size > MIN_VIDEO_BYTES:
        return dest

    url = DOWNLOAD_URL.format(identifier=identifier, filename=filename)
    return dest if _save_url(url, dest) else None


def _file_length(file_info: dict[str, Any]) -> float:
    try:
        return float(file_info.get("length") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _doc_text(doc: dict[str, Any]) -> str:
    title = str(doc.get("title", ""))
    description = str(doc.get("description", ""))
    identifier = str(doc.get("identifier", ""))
    return f"{title} {description} {identifier}".strip()


def _save_url(url: str, dest: Path) -> bool:
    import requests

    try:
        with requests.get(url, stream=True, timeout=180, headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code != 200:
                return False
            with dest.open("wb") as handle:
                for chunk in resp.iter_content(chunk_size=1 << 14):
                    handle.write(chunk)
        return dest.exists() and dest.stat().st_size > MIN_VIDEO_BYTES
    except Exception:  # noqa: BLE001
        if dest.exists():
            dest.unlink(missing_ok=True)
        return False


def _slug(text: str, max_len: int = 28) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    short = cleaned[:max_len] or "clip"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{short}-{digest}"
