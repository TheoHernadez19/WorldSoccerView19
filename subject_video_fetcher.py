"""Strict actual-subject video search before any generic b-roll.

For player stories (e.g. Messi): search Wikimedia Commons + Internet Archive
with headline-specific queries, accept only reusable licenses, reject broadcast
/ highlight / unclear-rights clips. When strict search finds little, a broader
headline-matched pass adds more story-specific clips before falling back to
photos + team/country stock b-roll.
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
    "creativecommons.org",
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
    "tommy robinson",
    "hooligan",
    "violence in belgium",
    "god of war",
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
    media_seed: int = 0,
    event_queries: list[str] | None = None,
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

    if not event_queries:
        event_queries = story_media.build_event_search_queries(
            entities,
            title=spec.title,
            event_title=spec.event_title,
            script=spec.script,
        )

    wiki_queries, archive_queries = _build_subject_video_queries(entities, spec, event_queries)
    wiki_queries = story_media.rotate_list(wiki_queries, media_seed)
    archive_queries = story_media.rotate_list(archive_queries, media_seed // 3 or media_seed)

    max_videos = max(6, beats_needed // 2)
    videos: list[Path] = []
    seen: set[str] = set()

    def _add(path: Path) -> None:
        key = str(path.resolve())
        if key not in seen and path.exists() and path.stat().st_size > MIN_VIDEO_BYTES:
            seen.add(key)
            videos.append(path)

    # Phase 1: strict Commons + strict Archive (reusable license required).
    for query in wiki_queries[:10]:
        if len(videos) >= max_videos:
            break
        for path in _search_commons_videos(query, assets_dir, player, per_query=2):
            _add(path)

    for query in archive_queries[:10]:
        if len(videos) >= max_videos:
            break
        for path in _search_archive_videos(query, assets_dir, player, entities, strict_license=True, per_query=2):
            _add(path)

    # Phase 2: headline Wikimedia search using full story queries.
    if len(videos) < max_videos // 2:
        for path in _search_headline_wikimedia(event_queries, assets_dir, player, entities, media_seed):
            if len(videos) >= max_videos:
                break
            _add(path)

    # Phase 3: ranked Archive fetcher (headline queries + B-roll scoring, relaxed license).
    if len(videos) < max(2, max_videos // 3):
        for path in _fetch_archive_story_clips(
            entities, event_queries, assets_dir, spec, max_videos=max_videos - len(videos)
        ):
            if len(videos) >= max_videos:
                break
            _add(path)

    result = SubjectVideoResult(videos=videos)
    label = _subject_label(player)

    if videos:
        result.log_line = f"Actual {label} video found: {len(videos)} safe clip(s)."
        print(result.log_line)
    else:
        result.log_line = f"No safe {label} video found; using photos + b-roll."
        print(result.log_line)

    result.photos = _fetch_subject_photos(entities, spec, assets_dir, player, media_seed=media_seed)
    result.broll = _fetch_context_broll(entities, assets_dir, player, media_seed=media_seed)
    return result


def _build_subject_video_queries(
    entities: StoryEntities,
    spec: Any,
    event_queries: list[str],
) -> tuple[list[str], list[str]]:
    """Story-specific Wikimedia + Archive queries from headline, visuals, and teams."""

    import story_media
    from story_media import PLAYER_COUNTRIES

    player = entities.primary_player or (entities.players[0] if entities.players else "")
    last = player.split()[-1] if player else ""
    country = PLAYER_COUNTRIES.get(player, "") if player else ""
    title = str(getattr(spec, "title", "") or getattr(spec, "event_title", "") or "")
    hook = str(getattr(spec, "hook", "") or "")

    wiki: list[str] = []
    archive: list[str] = []

    for query in event_queries:
        q = query.strip()
        if not q:
            continue
        wiki.append(q if "filetype:video" in q.lower() else f"filetype:video {q}")
        archive.append(q)

    if title:
        wiki.append(f"filetype:video {player} {title}" if player else f"filetype:video {title}")
        archive.append(f"{player} {title}".strip() if player else title)

    if hook and player:
        hook_clean = re.sub(r"[^\w\s'-]", " ", hook).strip()
        if hook_clean and len(hook_clean.split()) >= 2:
            wiki.append(f"filetype:video {player} {hook_clean[:60]}")
            archive.append(f"{player} {hook_clean[:60]}")

    if player:
        wiki.extend(
            [
                f"filetype:video {player}",
                f"filetype:video {last} football",
                f"filetype:video {player} World Cup",
                f"filetype:video {player} training",
                f"filetype:video {player} celebrating",
            ]
        )
        archive.extend(
            [
                player,
                f"{last} training",
                f"{last} football",
                f"{player} World Cup",
                f"{last} World Cup",
            ]
        )
        if country:
            wiki.extend(
                [
                    f"filetype:video {player} {country}",
                    f"filetype:video {country} national team",
                ]
            )
            archive.extend(
                [
                    f"{last} {country}",
                    f"{country} World Cup football",
                    f"{country} national team football",
                ]
            )

    for team in entities.teams[:2]:
        archive.append(f"{team} World Cup football")
        archive.append(f"{team} football fans")
        wiki.append(f"filetype:video {team} football")

    for visual in entities.visual_keywords[:6]:
        if player:
            wiki.append(f"filetype:video {player} {visual}")
            archive.append(f"{player} {visual}")
        archive.append(f"{visual} football")

    seen_w: set[str] = set()
    seen_a: set[str] = set()
    unique_wiki: list[str] = []
    unique_archive: list[str] = []
    for q in wiki:
        key = q.lower()
        if key not in seen_w:
            seen_w.add(key)
            unique_wiki.append(q)
    for q in archive:
        key = q.lower()
        if key not in seen_a:
            seen_a.add(key)
            unique_archive.append(q)
    return unique_wiki[:24], unique_archive[:24]


def _subject_label(player: str) -> str:
    last = player.split()[-1]
    return last if last else player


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


def _search_commons_videos(
    query: str,
    assets_dir: Path,
    player: str,
    *,
    per_query: int = 2,
) -> list[Path]:
    import wikimedia_fetcher

    clips_dir = Path(assets_dir) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    search = query if "filetype:video" in query.lower() else f"filetype:video {query}"
    pages = _commons_search(search, limit=20)
    found: list[Path] = []

    for page in pages:
        if len(found) >= per_query:
            break
        title = str(page.get("title", ""))
        if _is_rejected_content(title):
            continue
        if player and not _is_likely_player_footage(title, player):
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
        time.sleep(0.3)
    return found


def _search_headline_wikimedia(
    event_queries: list[str],
    assets_dir: Path,
    player: str,
    entities: StoryEntities,
    media_seed: int,
) -> list[Path]:
    """Use headline event queries against Wikimedia (less strict than subject-only Commons pass)."""

    import story_media
    import wikimedia_fetcher

    clips_dir = Path(assets_dir) / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    rotated = story_media.rotate_list(list(dict.fromkeys(event_queries)), media_seed)
    found: list[Path] = []

    for query in rotated[:8]:
        if len(found) >= 3:
            break
        for path in wikimedia_fetcher._search_videos(query, clips_dir, entities, limit=2):  # noqa: SLF001
            name = path.name.lower()
            if _is_rejected_content(name):
                continue
            if player and not _subject_in_text(name, player):
                # Allow team/country video when story is injury/absence (player may not appear in filename).
                country = story_media.PLAYER_COUNTRIES.get(player, "")
                if not (country and country.lower() in name):
                    if not any(team.lower() in name for team in entities.teams):
                        continue
            if path.stat().st_size > MIN_VIDEO_BYTES:
                found.append(path)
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
        str(meta.get("metadata", {}).get("collection", "")),
    ]
    for file_info in meta.get("files", [])[:5]:
        parts.append(str(file_info.get("license", "")))
    return " ".join(parts)


def _archive_license_ok(license_text: str, *, strict: bool) -> bool:
    if _is_reusable_license(license_text):
        return True
    if strict:
        return False
    text = (license_text or "").lower()
    if "creativecommons.org" in text:
        return True
    if any(token in text for token in ("opensource", "community_media", "opensource_media", "public domain")):
        return True
    return False


def _search_archive_videos(
    query: str,
    assets_dir: Path,
    player: str,
    entities: StoryEntities,
    *,
    strict_license: bool = True,
    per_query: int = 2,
) -> list[Path]:
    import archive_fetcher

    archive_dir = Path(assets_dir) / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    found: list[Path] = []

    for doc in archive_fetcher._search_items(query, rows=10):  # noqa: SLF001
        if len(found) >= per_query:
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
        if not _archive_license_ok(license_text, strict=strict_license):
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
        time.sleep(0.3)
    return found


def _fetch_archive_story_clips(
    entities: StoryEntities,
    event_queries: list[str],
    assets_dir: Path,
    spec: Any,
    *,
    max_videos: int = 4,
) -> list[Path]:
    """Use the ranked archive fetcher (headline queries + B-roll scoring)."""

    import archive_fetcher

    try:
        return archive_fetcher.fetch_story_media(
            entities,
            event_queries,
            assets_dir,
            max_videos=max_videos,
            title=str(getattr(spec, "title", "") or ""),
            hook=str(getattr(spec, "hook", "") or ""),
        )
    except Exception:  # noqa: BLE001
        return []


def _fetch_subject_photos(
    entities: StoryEntities,
    spec: Any,
    assets_dir: Path,
    player: str,
    *,
    media_seed: int = 0,
) -> list[Path]:
    import story_media
    import wikimedia_fetcher

    last = player.split()[-1]
    queries = story_media.build_event_search_queries(
        entities,
        title=str(getattr(spec, "title", "") or ""),
        event_title=str(getattr(spec, "event_title", "") or ""),
        script=str(getattr(spec, "script", "") or ""),
    )
    queries.extend(
        [
            player,
            f"{player} football",
            f"{player} celebrating",
            f"{player} World Cup",
            f"{last} football",
            f"{last} World Cup",
        ]
    )
    from story_media import PLAYER_COUNTRIES

    country = PLAYER_COUNTRIES.get(player, "")
    if country:
        queries.extend([f"{player} {country}", country, f"{country} football"])
    queries = story_media.rotate_list(queries, media_seed)

    photos: list[Path] = []
    seen: set[str] = set()
    for query in queries:
        if len(photos) >= 24:
            break
        for path in wikimedia_fetcher._search_images(query, Path(assets_dir) / "images", entities, limit=3):  # noqa: SLF001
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


def _fetch_context_broll(
    entities: StoryEntities,
    assets_dir: Path,
    player: str,
    *,
    media_seed: int = 0,
) -> list[Path]:
    """Team/country-specific stock clips — never labeled as subject footage."""

    import media_fetcher
    import story_media
    from story_media import PLAYER_COUNTRIES

    if not media_fetcher.have_pexels_key():
        return []

    country = PLAYER_COUNTRIES.get(player, "")
    queries = [
        "soccer stadium crowd night",
        "football stadium lights",
        "world cup stadium atmosphere",
        "football crowd celebrating goal",
        "soccer fans stadium pan",
        "stadium lights night football",
        "world cup fans atmosphere",
        "football match night stadium",
    ]
    if country:
        queries.extend(
            [
                f"{country} football fans stadium",
                f"{country} supporters celebrating",
                f"{country} national team fans",
                f"{country} world cup fans",
            ]
        )
    for team in entities.teams[:3]:
        queries.extend(
            [
                f"{team} football fans",
                f"{team} supporters stadium",
                f"{team} world cup celebration",
            ]
        )
    for visual in entities.visual_keywords[:4]:
        if "fans" in visual.lower() or "stadium" in visual.lower() or "celebration" in visual.lower():
            queries.append(visual)

    queries = story_media.rotate_list(queries, media_seed)
    pick = queries[: min(8, len(queries))]

    clips = media_fetcher.fetch_broll(
        pick,
        assets_dir,
        max_videos=6,
        max_photos=0,
        videos_per_query=1,
    )
    clip_videos = [p for p in clips if p.suffix.lower() in {".mp4", ".webm", ".mov"}]
    return story_media.rotate_paths(clip_videos, media_seed // 11 or media_seed)


def _slug(text: str, max_len: int = 32) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    short = cleaned[:max_len] or "media"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{short}-{digest}"
