"""Fetch event-specific player/team photos and videos from Wikimedia Commons.

Wikimedia hosts freely licensed photos and some short video clips of players,
national teams, and football events. No API key required.

Country flags come from flagcdn.com (free, no key).
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from story_media import StoryEntities

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
MIN_IMAGE_BYTES = 8_000
MIN_VIDEO_BYTES = 50_000

# ISO 3166-1 alpha-2 for flagcdn.com
COUNTRY_CODES: dict[str, str] = {
    "argentina": "ar",
    "algeria": "dz",
    "australia": "au",
    "austria": "at",
    "belgium": "be",
    "bolivia": "bo",
    "brazil": "br",
    "cameroon": "cm",
    "canada": "ca",
    "cape verde": "cv",
    "chile": "cl",
    "colombia": "co",
    "costa rica": "cr",
    "croatia": "hr",
    "denmark": "dk",
    "ecuador": "ec",
    "egypt": "eg",
    "england": "gb-eng",
    "france": "fr",
    "germany": "de",
    "ghana": "gh",
    "honduras": "hn",
    "iran": "ir",
    "iraq": "iq",
    "italy": "it",
    "ivory coast": "ci",
    "jamaica": "jm",
    "japan": "jp",
    "jordan": "jo",
    "mali": "ml",
    "mexico": "mx",
    "morocco": "ma",
    "netherlands": "nl",
    "new zealand": "nz",
    "nigeria": "ng",
    "norway": "no",
    "panama": "pa",
    "paraguay": "py",
    "peru": "pe",
    "poland": "pl",
    "portugal": "pt",
    "qatar": "qa",
    "saudi arabia": "sa",
    "senegal": "sn",
    "serbia": "rs",
    "south africa": "za",
    "south korea": "kr",
    "spain": "es",
    "sweden": "se",
    "switzerland": "ch",
    "tunisia": "tn",
    "turkey": "tr",
    "türkiye": "tr",
    "turkiye": "tr",
    "usa": "us",
    "united states": "us",
    "uruguay": "uy",
    "uzbekistan": "uz",
    "venezuela": "ve",
    "wales": "gb-wls",
}


def fetch_story_media(
    entities: StoryEntities,
    event_queries: list[str],
    out_dir: str | Path = "assets",
    *,
    max_videos: int = 3,
    max_images: int = 8,
    title: str = "",
    hook: str = "",
) -> list[Path]:
    """Download recent Wikimedia photos/videos + country flags for this story."""

    clips_dir = Path(out_dir) / "clips"
    images_dir = Path(out_dir) / "images"
    clips_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    results: list[Path] = []
    seen_video_q: set[str] = set()
    seen_image_q: set[str] = set()

    ordered_queries = _prioritize_queries(event_queries, entities)

    for query in ordered_queries:
        if len([p for p in results if p.suffix in {".mp4", ".webm"}]) >= max_videos:
            break
        key = query.lower()
        if key in seen_video_q:
            continue
        seen_video_q.add(key)
        time.sleep(0.4)
        for path in _search_videos(query, clips_dir, entities, limit=2):
            if path not in results:
                results.append(path)

    for query in ordered_queries:
        if len([p for p in results if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]) >= max_images:
            break
        key = query.lower()
        if key in seen_image_q:
            continue
        seen_image_q.add(key)
        time.sleep(0.4)
        for path in _search_images(query, images_dir, entities, limit=2):
            if path not in results:
                results.append(path)

    # Country flags for every team in the story (matchup shorts need both sides).
    if not entities.player_focused() and entities.teams:
        for team in entities.teams[:3]:
            flag = _fetch_flag(team, images_dir)
            if flag and flag not in results:
                results.append(flag)

    return results


def _prioritize_queries(queries: list[str], entities: StoryEntities) -> list[str]:
    """Put exact player-name queries first so Messi shorts fetch Messi before generic team clips."""

    import story_media

    player = entities.primary_player
    if not player:
        return queries

    player_lower = player.lower()
    last = player.split()[-1].lower()

    def rank(query: str) -> tuple[int, str]:
        q = query.lower()
        if q == player_lower:
            return (0, q)
        if last in q and player_lower.split()[0] in q:
            return (1, q)
        if last in q:
            return (2, q)
        if story_media.is_cutaway_query(query, entities):
            return (4, q)
        return (3, q)

    return sorted(dict.fromkeys(queries), key=rank)


def _min_relevance_score(entities: StoryEntities, query: str) -> float:
    import story_media

    if story_media.is_cutaway_query(query, entities):
        return 0.5
    if entities.player_focused():
        return 1.25
    return 1.0


def _file_year(page: dict, info: dict) -> int | None:
    import media_recency

    ext = info.get("extmetadata") or {}
    for key in ("DateTimeOriginal", "DateTime", "DateCreated", "Credit", "ImageDescription"):
        block = ext.get(key) or {}
        value = block.get("value") if isinstance(block, dict) else block
        year = media_recency.best_recent_year(str(value or ""))
        if year is not None:
            return year
    return media_recency.best_recent_year(str(page.get("title", "")))


def _is_recent_file(page: dict, info: dict) -> bool:
    import media_recency

    return media_recency.is_recent_year(_file_year(page, info), unknown_ok=True)


def _recency_score(page: dict, info: dict) -> float:
    import media_recency

    return media_recency.recency_bonus(
        " ".join(
            str(part)
            for part in (
                page.get("title", ""),
                _file_year(page, info),
            )
            if part
        )
    )


def _search_images(query: str, out_dir: Path, entities: StoryEntities, limit: int = 2) -> list[Path]:
    import story_media

    pages = _commons_search(f"filetype:bitmap {query}", limit=15)
    found: list[Path] = []
    candidates: list[tuple[float, dict]] = []

    for page in pages:
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = str(info.get("mime", ""))
        if not mime.startswith("image/"):
            continue
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        if width < 400 or height < 400:
            continue
        title = str(page.get("title", ""))
        if story_media.is_non_football_visual(title):
            continue
        if not story_media.has_football_visual_context(title, entities):
            continue
        cutaway = story_media.is_cutaway_query(query, entities)
        score = story_media.score_media_relevance(title, entities, query, cutaway=cutaway)
        if score < _min_relevance_score(entities, query):
            continue
        if not _is_recent_file(page, info):
            continue
        score += _recency_score(page, info)
        ratio = height / max(width, 1)
        score += ratio if ratio >= 1.0 else ratio * 0.5
        candidates.append((score, {"info": info, "title": title}))

    candidates.sort(key=lambda x: x[0], reverse=True)
    for score, item in candidates:
        if len(found) >= limit:
            break
        info = item["info"]
        url = info.get("thumburl") or info.get("url")
        if not url:
            continue
        ext = ".jpg" if "jpeg" in str(url) or "jpg" in str(url) else ".png"
        dest = out_dir / f"wikimedia-image-{_slug(query)}-{_slug(item['title'], 16)}{ext}"
        if dest.exists() and dest.stat().st_size > MIN_IMAGE_BYTES:
            found.append(dest)
            continue
        if _download(url, dest):
            found.append(dest)
    return found


def _search_videos(query: str, out_dir: Path, entities: StoryEntities, limit: int = 1) -> list[Path]:
    import story_media

    pages = _commons_search(f"filetype:video {query}", limit=12)
    found: list[Path] = []
    candidates: list[tuple[float, dict]] = []

    for page in pages:
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        mime = str(info.get("mime", ""))
        if not mime.startswith("video/"):
            continue
        title = str(page.get("title", ""))
        if story_media.is_non_football_visual(title):
            continue
        if not story_media.has_football_visual_context(title, entities):
            continue
        cutaway = story_media.is_cutaway_query(query, entities)
        score = story_media.score_media_relevance(title, entities, query, cutaway=cutaway)
        if score < _min_relevance_score(entities, query):
            continue
        if not _is_recent_file(page, info):
            continue
        width = int(info.get("width") or 0)
        height = int(info.get("height") or 0)
        if height and width and height >= width:
            score += 0.5
        score += _recency_score(page, info)
        candidates.append((score, {"info": info, "title": title}))

    candidates.sort(key=lambda x: x[0], reverse=True)
    for score, item in candidates:
        if len(found) >= limit:
            break
        url = item["info"].get("url")
        if not url:
            continue
        ext = ".webm" if "webm" in str(url) else ".mp4"
        dest = out_dir / f"wikimedia-video-{_slug(query)}-{_slug(item['title'], 16)}{ext}"
        if dest.exists() and dest.stat().st_size > MIN_VIDEO_BYTES:
            found.append(dest)
            continue
        if _download(url, dest):
            found.append(dest)
    return found


def _commons_search(search: str, limit: int = 12) -> list[dict]:
    import requests

    for attempt in range(3):
        try:
            resp = requests.get(
                COMMONS_API,
                params={
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": search,
                    "gsrnamespace": 6,
                    "gsrlimit": limit,
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime|extmetadata",
                    "iiurlwidth": 1080,
                },
                timeout=30,
                headers={"User-Agent": "WorldSoccerView/1.0 (local content bot; non-commercial)"},
            )
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code != 200:
                return []
            pages = resp.json().get("query", {}).get("pages", {})
            return list(pages.values())
        except Exception:  # noqa: BLE001
            if attempt < 2:
                time.sleep(1.0)
                continue
            return []
    return []


def _fetch_flag(team: str, out_dir: Path) -> Path | None:
    code = _country_code(team)
    if not code:
        return None
    dest = out_dir / f"flag-{code.replace('-', '_')}.png"
    if dest.exists() and dest.stat().st_size > MIN_IMAGE_BYTES:
        return dest
    url = f"https://flagcdn.com/w640/{code}.png"
    return dest if _download(url, dest) else None


def _country_code(team: str) -> str | None:
    lowered = team.lower().strip()
    if lowered in COUNTRY_CODES:
        return COUNTRY_CODES[lowered]
    for name, code in COUNTRY_CODES.items():
        if name in lowered or lowered in name:
            return code
    return None


def _download(url: str, dest: Path) -> bool:
    import requests
    import time

    min_size = MIN_VIDEO_BYTES if dest.suffix in {".mp4", ".webm", ".ogv"} else MIN_IMAGE_BYTES
    for attempt in range(4):
        try:
            with requests.get(
                url,
                stream=True,
                timeout=120,
                headers={"User-Agent": "WorldSoccerView/1.0 (local content bot; non-commercial)"},
            ) as resp:
                if resp.status_code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    return False
                with dest.open("wb") as handle:
                    for chunk in resp.iter_content(chunk_size=1 << 14):
                        handle.write(chunk)
            return dest.exists() and dest.stat().st_size > min_size
        except Exception:  # noqa: BLE001
            if dest.exists():
                dest.unlink(missing_ok=True)
            if attempt < 3:
                time.sleep(1.5 * (attempt + 1))
                continue
            return False
    return False


def _slug(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    short = cleaned[:max_len] or "media"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{short}-{digest}"
