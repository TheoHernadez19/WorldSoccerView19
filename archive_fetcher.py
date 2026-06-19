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
from datetime import datetime, timezone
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

# Candid player B-roll (training, walking, warm-up) — preferred for player shorts.
_PLAYER_BROLL_MARKERS = (
    "training", "practice", "warm up", "warm-up", "warmup", "walking", "walks",
    "tunnel", "arrival", "arriving", "entrance", "pitch side", "sideline",
    "gym", "session", "unveiling", "presentation", "behind the scenes",
    "pre-match", "prematch", "stretching", "jogging",
)

# Full-match replays/broadcasts — deprioritized for named-player stories.
_FULL_MATCH_MARKERS = (
    "full match", "transmisión completa", "transmissao completa", "televisión pública",
    " vs ", " v ", " x ", "fecha ", "grupo ",
)

_NON_FOOTBALL_MARKERS = (
    "god of war", "minecraft", "fortnite", "nba ", "nfl ", "rugby", "cricket",
    "video game", "gaming", " mod ", " mods ", "#godofwar", "talk show", "podcast",
)

# Alternate spellings / languages for national-team matching.
TEAM_ALIASES: dict[str, tuple[str, ...]] = {
    "argentina": ("argentina", "argentine", "argentiina", "argentiinaa", "albiceleste"),
    "brazil": ("brazil", "brazilian", "brasil", "seleção", "selecao"),
    "england": ("england", "english", "three lions"),
    "france": ("france", "french", "ranska", "les bleus"),
    "spain": ("spain", "spanish", "españa", "espana", "la roja"),
    "germany": ("germany", "german", "deutschland"),
    "portugal": ("portugal", "portuguese"),
    "netherlands": ("netherlands", "dutch", "holland"),
    "italy": ("italy", "italian", "italia"),
    "mexico": ("mexico", "mexican", "méxico"),
    "usa": ("usa", "united states", "usmnt", "american"),
    "cape verde": ("cape verde", "caboverde", "cabo verde"),
    "netherlands": ("netherlands", "dutch", "holland", "nederland"),
    "algeria": ("algeria", "algerian"),
    "senegal": ("senegal", "senegalese"),
    "saudi arabia": ("saudi arabia", "saudi", "ksa"),
}


def fetch_story_media(
    entities: StoryEntities,
    event_queries: list[str],
    out_dir: str | Path = "assets",
    *,
    max_videos: int = 4,
    title: str = "",
    hook: str = "",
) -> list[Path]:
    """Search Internet Archive and download the best-matching MP4 clips."""

    archive_dir = Path(out_dir) / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)

    queries = build_archive_search_queries(entities, event_queries, title=title, hook=hook)
    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for query in queries:
        if len(candidates) >= max_videos * 10:
            break
        time.sleep(0.35)
        for doc in _search_items(query, rows=8):
            identifier = str(doc.get("identifier", "")).strip()
            if not identifier or identifier in seen_ids:
                continue
            seen_ids.add(identifier)
            text = _doc_text(doc)
            if not matches_story_subject(text, entities, title=title, hook=hook):
                continue
            prominence = subject_prominence(str(doc.get("title", "")), str(doc.get("description", "")), entities, hook=hook)
            if prominence < 2.0:
                continue
            if not _is_recent_enough(doc):
                continue
            if not _is_football_related(text, entities):
                continue
            if entities.player_focused() and not _player_in_title(str(doc.get("title", "")), entities):
                continue
            tier, score = score_archive_relevance(
                text, entities, title=str(doc.get("title", "")), hook=hook
            )
            if tier >= 99:
                continue
            score += prominence
            if entities.player_focused() and _has_player_broll(text):
                score += 4.0
            candidates.append(
                {
                    "identifier": identifier,
                    "title": str(doc.get("title", "")),
                    "description": str(doc.get("description", "")),
                    "query": query,
                    "tier": tier,
                    "score": score,
                    "year": doc.get("year") or _extract_item_year(doc) or 0,
                    "broll": _has_player_broll(text),
                }
            )

    candidates.sort(
        key=lambda item: (
            0 if item.get("broll") else 1,
            item["tier"],
            -item["score"],
            -(item.get("year") or 0),
        )
    )
    results: list[Path] = []

    for item in candidates:
        if len(results) >= max_videos:
            break
        time.sleep(0.35)
        path = _download_best_mp4(item, archive_dir, entities, title=title, hook=hook)
        if path and path not in results:
            item_title = str(item.get("title", ""))
            if is_archive_relevant(
                _doc_text(item),
                entities,
                title=item_title,
                description=str(item.get("description", "")),
                hook=hook,
            ) and _is_recent_enough({**item, "title": item_title, "description": item.get("description", "")}):
                results.append(path)
            elif path.exists():
                path.unlink(missing_ok=True)

    return results


def build_archive_search_queries(
    entities: StoryEntities,
    event_queries: list[str],
    *,
    title: str = "",
    hook: str = "",
) -> list[str]:
    """Build story-specific Internet Archive queries (player, team, or event)."""

    from story_media import PLAYER_COUNTRIES

    queries: list[str] = []
    ctx = entities.event_context or "World Cup"
    primary = primary_story_subject(entities, title=title, hook=hook)
    has_subject = bool(primary or entities.primary_player or entities.teams)

    if entities.primary_player:
        player = entities.primary_player
        last = player.split()[-1]
        country = PLAYER_COUNTRIES.get(player, "")
        # Player B-roll first: training, walking, warm-up (short-form edit style).
        queries.extend(
            [
                f"{player} training",
                f"{player} warm up football",
                f"{player} walking football",
                f"{player} practice football",
                f"{last} training football",
                f"{player} arriving stadium",
                f"{player} tunnel walk",
                f"{player} pitch side",
            ]
        )
        if country:
            queries.extend(
                [
                    f"{player} {country} training",
                    f"{last} {country} national team training",
                ]
            )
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
                    f"{country} football fans",
                    f"{country} football supporters",
                ]
            )

    if primary:
        primary_lower = primary.lower()
        queries.extend(
            [
                f"{primary} {ctx} football",
                f"{primary} world cup football",
                f"{primary} national team football",
                f"{primary} football match",
                f"{primary} football fans",
                f"{primary} football supporters",
                f"{primary} football stadium",
                primary_lower,
            ]
        )
        for alias in _team_aliases(primary)[:3]:
            if alias != primary_lower:
                queries.append(f"{alias} {ctx} football")

    # Only search the opponent when the story is a head-to-head matchup.
    if primary and _is_matchup_story(entities, title=title, hook=hook):
        for team in entities.teams[:3]:
            if team.lower() == primary.lower():
                continue
            team_lower = team.lower()
            queries.extend(
                [
                    f"{primary} vs {team} {ctx} football",
                    f"{primary} {team} {ctx} football",
                    f"{team_lower} national team football",
                ]
            )

    if not has_subject:
        ctx_term = ctx or "football"
        for term in BASE_SEARCH_TERMS:
            queries.append(f"{term} {ctx_term}" if ctx_term else term)

    # Recent event fallbacks for any story (subject-specific when possible).
    ctx_term = ctx or "football"
    fallbacks = (
        f"{ctx_term} stadium fans",
        f"world cup {ctx_term} highlights",
        "world cup football fans",
        "fifa world cup stadium",
    )
    for fb in fallbacks:
        if primary:
            queries.append(f"{primary} {fb}")
        queries.append(fb)

    for query in event_queries[:4]:
        if has_subject and not _query_has_subject(query, entities):
            continue
        queries.append(query)

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        q = re.sub(r"\s+", " ", query).strip()
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        unique.append(q)
    return unique[:20]


def primary_story_subject(entities: StoryEntities, *, title: str = "", hook: str = "") -> str:
    """The main team/country the story is about (Argentina, France, etc.)."""

    from story_media import PLAYER_COUNTRIES

    if entities.primary_player:
        return PLAYER_COUNTRIES.get(entities.primary_player, "")

    blob = f"{title} {hook}".lower()
    for team in entities.teams:
        for alias in _team_aliases(team):
            if alias in blob:
                return team
    return entities.teams[0] if entities.teams else ""


def story_subject_terms(entities: StoryEntities, *, title: str = "", hook: str = "") -> list[str]:
    """All terms that identify teams/players in this story."""

    from story_media import PLAYER_COUNTRIES

    terms: list[str] = []
    primary = primary_story_subject(entities, title=title, hook=hook)

    teams_to_cover = list(entities.teams)
    if primary and primary not in teams_to_cover:
        teams_to_cover.insert(0, primary)

    for team in teams_to_cover:
        for alias in _team_aliases(team):
            if alias not in terms:
                terms.append(alias)

    for player in entities.players:
        for part in player.lower().split():
            if len(part) > 2 and part not in terms:
                terms.append(part)
        country = PLAYER_COUNTRIES.get(player, "")
        if country:
            for alias in _team_aliases(country):
                if alias not in terms:
                    terms.append(alias)

    return terms


def rival_subject_terms(entities: StoryEntities, *, title: str = "", hook: str = "") -> list[str]:
    """Teams mentioned in the story but not the primary subject."""

    primary = primary_story_subject(entities, title=title, hook=hook).lower()
    rivals: list[str] = []
    for team in entities.teams:
        if team.lower() == primary:
            continue
        rivals.extend(_team_aliases(team))
    return rivals


def matches_story_subject(text: str, entities: StoryEntities, *, title: str = "", hook: str = "") -> bool:
    """True when archive text references a story team/player and is football-related."""

    subjects = story_subject_terms(entities, title=title, hook=hook)
    if not subjects:
        return True
    lowered = text.lower()
    if not any(term in lowered for term in subjects):
        return False
    return _is_football_related(text, entities)


def subject_prominence(title: str, description: str, entities: StoryEntities, *, hook: str = "") -> float:
    """How prominently the story subject appears (not a passing mention in a rival-focused clip)."""

    subjects = story_subject_terms(entities, title=title, hook=hook)
    if not subjects:
        return 1.0

    title_l = title.lower()
    desc_l = description.lower()
    matched = [s for s in subjects if s in title_l or s in desc_l]
    if not matched:
        return 0.0

    score = 0.0

    for subject in matched:
        if title_l.startswith(subject):
            score += 5.0
        elif re.search(rf"\b{re.escape(subject)}\b\s*[-–—|v]", title_l):
            score += 4.5
        elif subject in title_l:
            score += 2.5

    if _title_leads_with_other_team(title_l, subjects):
        score -= 5.0

    if any(s in desc_l for s in matched) and score < 2.0:
        score += 1.0

    # News/broadcast packages that only mention the subject in passing (e.g. Finnish
    # "Ranska unelmafinaaliin Argentiinaa vastaan" when the story is about Argentina).
    _passing_mention_markers = (
        "jalkapallon", "mm-kisat", "mm kisat", "uutisaamu", "newswatch",
        "review 20", "world cup today", "transmission", "podcast",
    )
    if any(marker in title_l for marker in _passing_mention_markers):
        if not any(title_l.startswith(s) for s in matched):
            score -= 4.0

    rivals = rival_subject_terms(entities, title=title, hook=hook)
    for rival in rivals:
        if rival not in title_l:
            continue
        rival_pos = title_l.find(rival)
        subject_pos = min((title_l.find(s) for s in matched if s in title_l), default=999)
        if rival_pos >= 0 and (subject_pos == 999 or rival_pos < subject_pos):
            score -= 3.0

    return score


def is_archive_relevant(
    text: str,
    entities: StoryEntities,
    *,
    title: str = "",
    description: str = "",
    hook: str = "",
    min_prominence: float = 2.0,
) -> bool:
    if not matches_story_subject(text, entities, title=title, hook=hook):
        return False
    if not _is_recent_enough({"title": title, "description": description, "identifier": text[:80]}):
        return False
    return subject_prominence(title or text, description, entities, hook=hook) >= min_prominence


def _team_aliases(team: str) -> list[str]:
    lowered = team.lower().strip()
    aliases = list(TEAM_ALIASES.get(lowered, (lowered,)))
    if lowered not in aliases:
        return [lowered, *aliases]
    return list(aliases)


def _query_has_subject(query: str, entities: StoryEntities) -> bool:
    lowered = query.lower()
    for term in story_subject_terms(entities):
        if term in lowered:
            return True
    for player in entities.players:
        if player.lower() in lowered:
            return True
    return False


def _title_leads_with_other_team(title_l: str, subjects: list[str]) -> bool:
    """True when the title opens with a national team that is not the story subject."""

    subject_set = set(subjects)
    for _country, aliases in TEAM_ALIASES.items():
        if any(alias in subject_set for alias in aliases):
            continue
        for alias in sorted(aliases, key=len, reverse=True):
            if title_l.startswith(alias) or re.match(rf"^{re.escape(alias)}\b", title_l):
                return True
    return False


def _is_matchup_story(entities: StoryEntities, *, title: str = "", hook: str = "") -> bool:
    """True when the story title/hook names both sides (Argentina vs France, etc.)."""

    if len(entities.teams) < 2:
        return False
    blob = f"{title} {hook}".lower()
    if re.search(r"\b(vs\.?|v|versus|beat|defeat|face|host)\b", blob):
        return True
    mentioned = sum(1 for team in entities.teams[:2] if any(a in blob for a in _team_aliases(team)))
    return mentioned >= 2


def score_archive_relevance(text: str, entities: StoryEntities, *, title: str = "", hook: str = "") -> tuple[int, float]:
    """Return ``(tier, score)`` where lower tier is better.

    Tiers:
        1 — World Cup + story subject
        2 — National team relevance
        3 — Stadium footage
        4 — Fan footage
        5 — Generic football footage
    """

    from story_media import PLAYER_COUNTRIES

    if not matches_story_subject(text, entities, title=title, hook=hook):
        return 99, 0.0

    lowered = text.lower()
    tier = 5
    score = subject_prominence(title or text, "", entities, hook=hook)

    subjects = story_subject_terms(entities, title=title, hook=hook)
    if any(term in lowered for term in subjects):
        tier = min(tier, 2)
        score += 2.0

    if any(marker in lowered for marker in _WORLD_CUP_MARKERS):
        if subjects and any(term in lowered for term in subjects):
            tier = 1
            score += 3.0

    if entities.primary_player:
        parts = [p.lower() for p in entities.primary_player.split()]
        if any(part in lowered for part in parts):
            score += 2.5
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and country.lower() in lowered:
            score += 1.0
        if _has_player_broll(lowered):
            tier = min(tier, 2)
            score += 4.0
        elif _has_full_match_broadcast(lowered):
            score -= 3.0
            tier = max(tier, 4)

    if any(marker in lowered for marker in _STADIUM_MARKERS):
        tier = min(tier, 3)
        score += 1.0

    if any(marker in lowered for marker in _FAN_MARKERS):
        tier = min(tier, 4)
        score += 1.0

    if any(marker in lowered for marker in _FOOTBALL_MARKERS):
        score += 0.5

    return tier, score


def list_cached_clips(out_dir: str | Path = "assets") -> list[Path]:
    archive_dir = Path(out_dir) / "archive"
    if not archive_dir.exists():
        return []
    clips: list[Path] = []
    for ext in ("*.mp4", "*.mov", "*.webm", "*.mkv"):
        for path in sorted(archive_dir.glob(ext)):
            if _is_recent_enough({"title": path.stem, "description": "", "identifier": path.stem}):
                clips.append(path)
    return clips


def min_archive_year() -> int:
    import media_recency

    return media_recency.min_media_year()


def _has_player_broll(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _PLAYER_BROLL_MARKERS)


def _has_full_match_broadcast(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _FULL_MATCH_MARKERS)


def _player_in_title(title: str, entities: StoryEntities) -> bool:
    if not entities.primary_player:
        return True
    title_l = title.lower()
    parts = [p.lower() for p in entities.primary_player.split() if len(p) > 2]
    return any(part in title_l for part in parts)


def _is_football_related(text: str, entities: StoryEntities) -> bool:
    lowered = text.lower()
    if any(marker in lowered for marker in _NON_FOOTBALL_MARKERS):
        return False
    footballish = (
        *_FOOTBALL_MARKERS,
        *_PLAYER_BROLL_MARKERS,
        *_WORLD_CUP_MARKERS,
        "mls", "inter miami", "psg", "barcelona", "barça", "la liga", "goal",
    )
    if any(marker in lowered for marker in footballish):
        return True
    if entities.primary_player:
        parts = [p.lower() for p in entities.primary_player.split() if len(p) > 2]
        if any(part in lowered for part in parts):
            return any(
                marker in lowered
                for marker in ("football", "soccer", "fifa", "world cup", "national team", "mls", "miami")
            )
    if entities.teams:
        for team in entities.teams:
            if any(alias in lowered for alias in _team_aliases(team)):
                return True
    return not (entities.player_focused() or entities.teams)


def _extract_item_year(doc: dict[str, Any]) -> int | None:
    import media_recency

    for key in ("year", "date", "publicdate", "addeddate"):
        value = doc.get(key)
        if value is None:
            continue
        year = media_recency.best_recent_year(str(value))
        if year is not None:
            return year

    combined = " ".join(str(doc.get(field, "")) for field in ("title", "description", "identifier"))
    return media_recency.best_recent_year(combined)


def _is_recent_enough(doc: dict[str, Any]) -> bool:
    """True when the item is from the last 8 years (year required for Archive)."""

    import media_recency

    year = doc.get("year")
    if year is not None:
        try:
            return media_recency.is_recent_year(int(year), unknown_ok=False)
        except (TypeError, ValueError):
            pass
    return media_recency.is_recent_year(_extract_item_year(doc), unknown_ok=False)


def _search_items(query: str, *, rows: int = 8) -> list[dict[str, Any]]:
    import requests

    min_year = min_archive_year()
    max_year = datetime.now(timezone.utc).year
    search = f"{query} AND mediatype:movies AND year:[{min_year} TO {max_year}]"
    for attempt in range(3):
        try:
            resp = requests.get(
                SEARCH_URL,
                params={
                    "q": search,
                    "fl[]": ["identifier", "title", "description", "year", "date"],
                    "rows": rows,
                    "sort[]": "year desc",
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


def _download_best_mp4(
    item: dict[str, Any],
    out_dir: Path,
    entities: StoryEntities,
    *,
    title: str = "",
    hook: str = "",
) -> Path | None:
    identifier = str(item.get("identifier", "")).strip()
    if not identifier:
        return None

    files = _item_mp4_files(identifier)
    if not files:
        return None

    text = _doc_text(item)
    if not matches_story_subject(text, entities, title=title, hook=hook):
        return None
    ranked_files: list[tuple[tuple[int, float, float, int], dict[str, Any]]] = []
    for file_info in files:
        file_text = f"{text} {file_info.get('name', '')}"
        tier, score = score_archive_relevance(
            file_text,
            entities,
            title=str(item.get("title", "")),
            hook=hook,
        )
        if tier >= 99:
            continue
        length = _file_length(file_info)
        size = int(file_info.get("size") or 0)
        ranked_files.append(((tier, -score, length, size), file_info))

    ranked_files.sort(key=lambda pair: pair[0])
    for _, file_info in ranked_files:
        path = _download_mp4(identifier, file_info, item.get("query", ""), out_dir, item=item)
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


def _download_mp4(identifier: str, file_info: dict[str, Any], query: str, out_dir: Path, *, item: dict[str, Any] | None = None) -> Path | None:
    filename = str(file_info.get("name", "")).strip()
    if not filename:
        return None

    title = str((item or {}).get("title", "") or identifier)
    dest = out_dir / f"archive-{_slug(title, 48)}.mp4"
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
