"""Strict actual-subject video search before any generic b-roll.

For player stories (e.g. Messi): search Wikimedia Commons + Internet Archive
with headline-specific queries, accept only reusable licenses, reject broadcast
/ highlight / unclear-rights clips. Log clearly whether real subject video was
found or the pipeline falls back to photos + generic b-roll.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from story_media import StoryEntities

COMMONS_API = "https://commons.wikimedia.org/w/api.php"
ARCHIVE_SEARCH = "https://archive.org/advancedsearch.php"
ARCHIVE_META = "https://archive.org/metadata/{identifier}"
USER_AGENT = "WorldSoccerView/1.0 (local content bot; non-commercial)"
MIN_VIDEO_BYTES = 50_000

REUSABLE_LICENSE_MARKERS = (
    "public domain",
    "publicdomain",
    "cc0",
    "cc-zero",
    "cc by",
    "cc-by",
    "cc by-sa",
    "cc-by-sa",
    "creative commons attribution",
    "pd-us",
    "pd us",
)

REJECT_LICENSE_MARKERS = (
    "all rights reserved",
    "copyrighted",
    "copyright",
    "fair use",
    "non-free",
    "non free",
    "unknown license",
    "permission required",
    "all rights",
)

REJECT_CONTENT_MARKERS = (
    "broadcast",
    "bein sport",
    "espn",
    "sky sports",
    "bt sport",
    "fox sports",
    "dazn",
    "telecast",
    "television",
    "full match",
    "match replay",
    "highlights compilation",
    "best goals compilation",
    "youtube",
    "yt:",
    "premier league highlights",
    "champions league highlights",
    "transmisión",
    "transmissao completa",
    "televisión pública",
    "rise of a legend",
    "documentary",
    "jogosdehoje",
    "headline news",
    "noticias",
    "deportes :",
    "flip book",
    "barracos de televis",
    "televisão",
    "televisao",
)

# TV news / station dumps on Archive — not usable as subject footage.
BROADCAST_TITLE_PATTERNS = (
    re.compile(r"^[A-Z0-9_]{4,}:\s", re.I),
    re.compile(r"\b(january|february|march|april|may|june|july|august|september|october|november|december)\s+\d{1,2},\s+\d{4}\b", re.I),
    re.compile(r"\b\d{1,2}:\d{2}(am|pm)\b", re.I),
    re.compile(r"\b(cst|est|pst|utc|cest|wit|irst|vet)\b", re.I),
)


@dataclass
class SubjectVideoResult:
    videos: list[Path] = field(default_factory=list)
    photos: list[Path] = field(default_factory=list)
    broll: list[Path] = field(default_factory=list)
    log_line: str = ""


def gather_player_story_media(
    spec: Any,
    assets_dir: Path,
    *,
    beats_needed: int = 12,
) -> SubjectVideoResult:
    """Media plan for a player-focused short: actual subject video first."""

    import story_media

    entities = story_media.extract_story_entities(
        title=spec.title,
        event_title=spec.event_title,
        hook=spec.hook,
        script=spec.script,
        hashtags=spec.hashtags,
        home_team=spec.home_team,
        away_team=spec.away_team,
    )
    player = entities.primary_player or (entities.players[0] if entities.players else "")
    if not player:
        return SubjectVideoResult(log_line="No primary player; skipping subject video search.")

    wiki_queries, archive_queries = _subject_video_queries(player)
    videos: list[Path] = []
    seen: set[str] = set()

    for query in wiki_queries:
        if len(videos) >= max(4, beats_needed // 4):
            break
        for path in _search_commons_videos(query, assets_dir, player):
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                videos.append(path)

    for query in archive_queries:
        if len(videos) >= max(4, beats_needed // 4):
            break
        for path in _search_archive_videos(query, assets_dir, player, entities):
            key = str(path.resolve())
            if key not in seen:
                seen.add(key)
                videos.append(path)

    result = SubjectVideoResult(videos=videos)
    label = _subject_label(player)

    if videos:
        result.log_line = f"Actual {label} video found: {len(videos)} safe clip(s)."
        print(result.log_line)
    else:
        result.log_line = f"No safe {label} video found; using photos + b-roll."
        print(result.log_line)

    result.photos = _fetch_subject_photos(entities, spec, assets_dir, player)
    result.broll = _fetch_stadium_broll(entities, assets_dir, player)
    return result


def _subject_label(player: str) -> str:
    last = player.split()[-1]
    return last if last else player


def _subject_video_queries(player: str) -> tuple[list[str], list[str]]:
    """Wikimedia search strings and plain Archive search strings."""

    from story_media import PLAYER_COUNTRIES

    last = player.split()[-1]
    country = PLAYER_COUNTRIES.get(player, "")

    if "messi" in player.lower():
        wiki = [
            "Lionel Messi filetype:video",
            "Messi video",
            "Lionel Messi Argentina video",
            "Lionel Messi training video",
        ]
        archive = [
            "Lionel Messi",
            "Messi Argentina",
            "Messi training",
            "Messi football",
        ]
        return wiki, archive

    wiki = [
        f"{player} filetype:video",
        f"{last} video",
        f"{player} training video",
    ]
    archive = [
        player,
        f"{last} training",
        f"{last} football",
    ]
    if country:
        wiki.append(f"{player} {country} video")
        archive.append(f"{last} {country}")
    return wiki, archive


def _subject_in_text(text: str, player: str) -> bool:
    lowered = text.lower()
    parts = [p.lower() for p in player.split() if len(p) > 2]
    return any(part in lowered for part in parts)


def _subject_in_title_or_identifier(title: str, identifier: str, player: str) -> bool:
    """Archive hits must name the player in title or identifier — not only in description."""

    blob = f"{title} {identifier}".lower()
    parts = [p.lower() for p in player.split() if len(p) > 2]
    return any(part in blob for part in parts)


def _looks_like_broadcast_dump(title: str, identifier: str) -> bool:
    blob = f"{title} {identifier}"
    if _is_rejected_content(title, identifier):
        return True
    return any(pattern.search(blob) for pattern in BROADCAST_TITLE_PATTERNS)


def _is_likely_player_footage(title: str, player: str) -> bool:
    """Drop false-positive Commons hits (books, F1 metaphors, flip-book demos)."""

    text = title.lower()
    if not _subject_in_text(title, player):
        return False
    false_positive_markers = (
        "ajax", " boek", "book about", "flip book", "f1-", "f1 ", "coulthard",
        "paradisus sponsi", "myrrhae",
    )
    if any(marker in text for marker in false_positive_markers):
        return False
    return True


def _is_reusable_license(license_text: str) -> bool:
    text = (license_text or "").lower().strip()
    if not text:
        return False
    if any(marker in text for marker in REJECT_LICENSE_MARKERS):
        return False
    return any(marker in text for marker in REUSABLE_LICENSE_MARKERS)


def _is_rejected_content(title: str, description: str = "") -> bool:
    blob = f"{title} {description}".lower()
    return any(marker in blob for marker in REJECT_CONTENT_MARKERS)


def _commons_license_text(page: dict, info: dict) -> str:
    parts: list[str] = []
    ext = info.get("extmetadata") or {}
    for key in ("LicenseShortName", "License", "LicenseUrl", "UsageTerms", "Copyrighted"):
        block = ext.get(key) or {}
        value = block.get("value") if isinstance(block, dict) else block
        if value:
            parts.append(str(value))
    parts.append(str(page.get("title", "")))
    return " ".join(parts)


def _search_commons_videos(query: str, assets_dir: Path, player: str) -> list[Path]:
    import wikimedia_fetcher

    clips_dir = Path(assets_dir) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    search = query if "filetype:video" in query.lower() else f"filetype:video {query}"
    pages = _commons_search(search, limit=15)
    found: list[Path] = []

    for page in pages:
        if len(found) >= 2:
            break
        title = str(page.get("title", ""))
        if _is_rejected_content(title):
            continue
        if not _is_likely_player_footage(title, player):
            continue
        infos = page.get("imageinfo") or []
        if not infos:
            continue
        info = infos[0]
        if not str(info.get("mime", "")).startswith(("video/", "application/ogg")):
            continue
        license_text = _commons_license_text(page, info)
        if not _is_reusable_license(license_text):
            continue
        url = info.get("url")
        if not url:
            continue
        ext = ".ogv" if "ogv" in str(url) else ".webm" if "webm" in str(url) else ".mp4"
        dest = clips_dir / f"wikimedia-subject-{_slug(query)}-{_slug(title, 14)}{ext}"
        if dest.exists() and dest.stat().st_size > MIN_VIDEO_BYTES:
            found.append(dest)
            continue
        if wikimedia_fetcher._download(url, dest):  # noqa: SLF001 — shared downloader
            found.append(dest)
        time.sleep(0.35)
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
                },
                timeout=30,
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if resp.status_code != 200:
                return []
            return list(resp.json().get("query", {}).get("pages", {}).values())
        except Exception:  # noqa: BLE001
            if attempt < 2:
                time.sleep(1.0)
    return []


def _archive_item_license(identifier: str) -> str:
    import requests

    try:
        meta = requests.get(
            ARCHIVE_META.format(identifier=identifier),
            timeout=30,
            headers={"User-Agent": USER_AGENT},
        ).json()
    except Exception:  # noqa: BLE001
        return ""
    parts = [
        str(meta.get("metadata", {}).get("license", "")),
        str(meta.get("metadata", {}).get("licenseurl", "")),
        str(meta.get("metadata", {}).get("rights", "")),
    ]
    for file_info in meta.get("files", [])[:5]:
        parts.append(str(file_info.get("license", "")))
    return " ".join(parts)


def _search_archive_videos(
    query: str,
    assets_dir: Path,
    player: str,
    entities: StoryEntities,
) -> list[Path]:
    import archive_fetcher

    archive_dir = Path(assets_dir) / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    found: list[Path] = []

    for doc in archive_fetcher._search_items(query, rows=8):  # noqa: SLF001
        if len(found) >= 2:
            break
        identifier = str(doc.get("identifier", "")).strip()
        title = str(doc.get("title", ""))
        description = str(doc.get("description", ""))
        if not identifier or not _subject_in_title_or_identifier(title, identifier, player):
            continue
        if _looks_like_broadcast_dump(title, identifier):
            continue
        if _is_rejected_content(title, description):
            continue
        if archive_fetcher._has_full_match_broadcast(f"{title} {description}"):  # noqa: SLF001
            continue
        license_text = _archive_item_license(identifier)
        if not license_text or not _is_reusable_license(license_text):
            continue
        if not archive_fetcher._is_recent_enough(doc):  # noqa: SLF001
            continue
        if not archive_fetcher.matches_story_subject(  # noqa: SLF001
            f"{title} {description}", entities, title=title, hook=""
        ):
            continue
        item = {"identifier": identifier, "title": title, "description": description}
        path = archive_fetcher._download_best_mp4(  # noqa: SLF001
            item, archive_dir, entities, title=title, hook=""
        )
        if path and path.stat().st_size > MIN_VIDEO_BYTES:
            found.append(path)
        time.sleep(0.35)
    return found


def _fetch_subject_photos(entities: StoryEntities, spec: Any, assets_dir: Path, player: str) -> list[Path]:
    import story_media
    import wikimedia_fetcher

    last = player.split()[-1]
    queries = [
        player,
        f"{player} football",
        f"{player} celebrating",
        f"{player} World Cup",
        f"{player} Argentina" if "messi" in player.lower() else f"{player} national team",
        f"{last} football",
        f"{last} World Cup",
    ]
    from story_media import PLAYER_COUNTRIES

    country = PLAYER_COUNTRIES.get(player, "")
    if country:
        queries.extend([f"{player} {country}", country, f"{country} football"])

    photos: list[Path] = []
    seen: set[str] = set()
    for query in queries:
        if len(photos) >= 20:
            break
        for path in wikimedia_fetcher._search_images(query, Path(assets_dir) / "images", entities, limit=4):  # noqa: SLF001
            key = story_media.photo_fingerprint(path)
            if key not in seen:
                seen.add(key)
                photos.append(path)

    flag = wikimedia_fetcher._fetch_flag(country or "", Path(assets_dir) / "images") if country else None  # noqa: SLF001
    if flag:
        flag_key = story_media.photo_fingerprint(flag)
        if flag_key not in seen:
            photos.insert(0, flag)
    return photos


def _fetch_stadium_broll(entities: StoryEntities, assets_dir: Path, player: str) -> list[Path]:
    """Generic stadium/crowd clips — never labeled as subject footage."""

    import media_fetcher
    import os

    if not media_fetcher.have_pexels_key():
        return []

    from story_media import PLAYER_COUNTRIES

    country = PLAYER_COUNTRIES.get(player, "")
    queries = [
        "soccer stadium crowd night",
        "football stadium lights",
        "world cup stadium atmosphere",
    ]
    if country:
        queries.append(f"{country} football fans stadium")

    clips = media_fetcher.fetch_broll(
        queries,
        assets_dir,
        max_videos=5,
        max_photos=0,
        videos_per_query=1,
    )
    return [p for p in clips if p.suffix.lower() in {".mp4", ".webm", ".mov"}]


def _slug(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    short = cleaned[:max_len] or "media"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{short}-{digest}"
