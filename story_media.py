"""Extract players/teams from a story and build targeted media search queries.

Used by the video generator to fetch Pexels b-roll and photos that match the
actual subject (Mbappé, France, Messi, etc.) instead of random soccer clips.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from scoring import WORLD_CUP_TEAMS_TO_TRACK


def photo_fingerprint(path: Path | str) -> str:
    """Same Wikimedia asset often appears under multiple query-based filenames."""

    name = Path(path).name.lower()
    match = re.search(r"file-[^.-]+-([a-f0-9]{6})", name)
    if match:
        return match.group(1)
    match = re.search(r"-([a-f0-9]{6})\.(jpg|jpeg|png|webp)$", name)
    if match:
        return match.group(1)
    return str(Path(path).resolve())


def dedupe_unique_photos(photos: list[Path]) -> list[Path]:
    """Drop duplicate stills (same underlying file, different local names)."""

    unique: list[Path] = []
    seen: set[str] = set()
    for path in photos:
        key = photo_fingerprint(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def story_seed(*parts: str) -> int:
    """Stable integer seed from post id / title for hook and media variation."""

    import hashlib

    blob = "|".join(p.strip().lower() for p in parts if p and str(p).strip())
    if not blob:
        return 0
    return int(hashlib.sha256(blob.encode()).hexdigest()[:8], 16)


def rotate_paths(paths: list[Path], seed: int) -> list[Path]:
    """Rotate a path list so each story starts with a different first clip/photo."""

    if not paths or seed <= 0:
        return list(paths)
    offset = seed % len(paths)
    return [*paths[offset:], *paths[:offset]]


def rotate_list(items: list[str], seed: int) -> list[str]:
    """Rotate string lists (search queries, templates) per story."""

    if not items or seed <= 0:
        return list(items)
    offset = seed % len(items)
    return [*items[offset:], *items[:offset]]

# Known players -> preferred Pexels/search display name.
# Player -> national team (helps Wikimedia/Getty search queries).
PLAYER_COUNTRIES: dict[str, str] = {
    "Lionel Messi": "Argentina",
    "Kylian Mbappé": "France",
    "Erling Haaland": "Norway",
    "Cristiano Ronaldo": "Portugal",
    "Neymar": "Brazil",
    "Lamine Yamal": "Spain",
    "Jude Bellingham": "England",
    "Vinicius Jr": "Brazil",
    "Bukayo Saka": "England",
    "Cole Palmer": "England",
    "Harry Kane": "England",
    "Mohamed Salah": "Egypt",
    "Luka Modric": "Croatia",
    "Kevin De Bruyne": "Belgium",
    "Robert Lewandowski": "Poland",
    "Jamal Musiala": "Germany",
    "Florian Wirtz": "Germany",
    "Ousmane Dembele": "France",
    "Thomas Tuchel": "Germany",
}

PLAYER_NAMES: dict[str, str] = {
    "messi": "Lionel Messi",
    "lionel messi": "Lionel Messi",
    "mbappe": "Kylian Mbappé",
    "mbappé": "Kylian Mbappé",
    "kylian mbappe": "Kylian Mbappé",
    "haaland": "Erling Haaland",
    "erling haaland": "Erling Haaland",
    "ronaldo": "Cristiano Ronaldo",
    "cristiano ronaldo": "Cristiano Ronaldo",
    "neymar": "Neymar",
    "yamal": "Lamine Yamal",
    "lamine yamal": "Lamine Yamal",
    "bellingham": "Jude Bellingham",
    "vinicius": "Vinicius Jr",
    "saka": "Bukayo Saka",
    "palmer": "Cole Palmer",
    "kane": "Harry Kane",
    "salah": "Mohamed Salah",
    "modric": "Luka Modric",
    "modrić": "Luka Modric",
    "de bruyne": "Kevin De Bruyne",
    "lewandowski": "Robert Lewandowski",
    "musiala": "Jamal Musiala",
    "wirtz": "Florian Wirtz",
    "dembele": "Ousmane Dembele",
    "dembélé": "Ousmane Dembele",
    "tuchel": "Thomas Tuchel",
    "vozinha": "Vozinha",
}

_SORTED_PLAYER_KEYS = sorted(PLAYER_NAMES.keys(), key=len, reverse=True)


def _primary_player(title: str, lowered_blob: str, players: list[str]) -> str:
    title_l = (title or "").lower()
    for key in _SORTED_PLAYER_KEYS:
        if key in title_l:
            return PLAYER_NAMES[key]
    return players[0] if players else ""

TEAM_DISPLAY: dict[str, str] = {
    "usa": "USA",
    "united states": "USA",
    "usmnt": "USA",
    "south korea": "South Korea",
    "korea": "South Korea",
    "ivory coast": "Ivory Coast",
    "cote d'ivoire": "Ivory Coast",
    "cape verde": "Cape Verde",
}

_EXTRA_TEAMS = ("algeria", "senegal", "iraq", "panama")
_SORTED_TEAMS = sorted(set(WORLD_CUP_TEAMS_TO_TRACK) | set(_EXTRA_TEAMS), key=len, reverse=True)

_INVALID_TEAM_TAIL = {
    "hat", "trick", "hero", "world", "cup", "live", "the", "into", "history", "writes",
    "nets", "win", "wins", "goal", "goals", "scores", "report", "highlights",
}


def _clean_team_label(name: str) -> str | None:
    parts = name.strip().split()
    while len(parts) > 1 and parts[-1].lower().rstrip("-") in _INVALID_TEAM_TAIL:
        parts.pop()
    if not parts:
        return None
    label = " ".join(parts)
    return label if len(label) >= 3 else None


def _add_team(teams: list[str], name: str) -> None:
    cleaned = _clean_team_label(name)
    if cleaned and cleaned not in teams:
        teams.append(cleaned)


@dataclass
class StoryEntities:
    players: list[str] = field(default_factory=list)
    teams: list[str] = field(default_factory=list)
    event_context: str = ""
    visual_keywords: list[str] = field(default_factory=list)
    primary_player: str = ""

    def keywords(self) -> list[str]:
        parts: list[str] = []
        if self.primary_player:
            parts.extend(re.findall(r"[a-z0-9]+", self.primary_player.lower()))
        for player in self.players:
            parts.extend(re.findall(r"[a-z]+", player.lower()))
        for team in self.teams:
            parts.extend(re.findall(r"[a-z]+", team.lower()))
        for visual in self.visual_keywords:
            parts.extend(re.findall(r"[a-z0-9]+", visual.lower()))
        return [p for p in dict.fromkeys(parts) if len(p) > 2 or p.isdigit()]

    def has_subjects(self) -> bool:
        return bool(self.players or self.teams)

    def player_focused(self) -> bool:
        return bool(self.primary_player)


def extract_story_entities(
    *,
    title: str = "",
    script: str = "",
    hook: str = "",
    event_title: str = "",
    hashtags: list[str] | None = None,
    home_team: str = "",
    away_team: str = "",
) -> StoryEntities:
    tag_text = " ".join(str(t) for t in (hashtags or []))
    blob = " ".join(part for part in (title, event_title, hook, script, tag_text, home_team, away_team) if part)
    lowered = blob.lower().replace("hat-trick", "hat trick")

    players: list[str] = []
    for key in _SORTED_PLAYER_KEYS:
        if key in lowered:
            name = PLAYER_NAMES[key]
            if name not in players:
                players.append(name)

    teams: list[str] = []
    for token in _SORTED_TEAMS:
        if re.search(rf"\b{re.escape(token)}\b", lowered):
            display = TEAM_DISPLAY.get(token, token.title())
            _add_team(teams, display)

    for match in re.finditer(
        r"\b([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s+(?:vs\.?|v|beat|defeat|draw with|held|face|host)\s+([A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\b",
        blob,
    ):
        for side in match.groups():
            cleaned = _clean_team_label(side)
            if not cleaned:
                continue
            side_lower = cleaned.lower()
            for token in _SORTED_TEAMS:
                if token in side_lower or side_lower in token:
                    display = TEAM_DISPLAY.get(token, cleaned)
                    _add_team(teams, display)
                    break
            else:
                _add_team(teams, cleaned)

    if home_team.strip():
        _add_team(teams, home_team.strip())
    if away_team.strip():
        _add_team(teams, away_team.strip())

    event_context = _detect_event_context(lowered)
    visual_keywords = _extract_visual_keywords(lowered)
    primary_player = _primary_player(title or event_title, lowered, players)
    return StoryEntities(
        players=players[:3],
        teams=teams[:4],
        event_context=event_context,
        visual_keywords=visual_keywords,
        primary_player=primary_player,
    )


def _extract_visual_keywords(text: str) -> list[str]:
    """Story-specific visual search hints (age, records, celebrations, etc.)."""

    visuals: list[str] = []

    age = None
    for pattern in (
        r"\b(?:age|turned|turns|at)\s*(\d{1,2})\b",
        r"\b(\d{2})\s*years?\s*old\b",
        r"\b(\d{1,2})\s*year[\s-]old\b",
    ):
        match = re.search(pattern, text)
        if match:
            age = match.group(1)
            break

    if age:
        visuals.extend(
            [
                f"birthday cake {age}",
                f"number {age}",
                f"{age} birthday celebration",
            ]
        )

    goal_ord = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+(?:world cup\s+)?goal", text)
    if goal_ord:
        n = goal_ord.group(1)
        visuals.extend([f"number {n}", f"{n} goals celebration"])

    if "hat trick" in text:
        visuals.extend(["hat trick celebration", "scores three goals", "celebrating hat trick"])

    if "record" in text or "historic" in text or "history" in text:
        visuals.extend(["world record", "history making", "trophy celebration"])

    if "birthday" in text and not age:
        visuals.append("birthday cake celebration")

    if "retire" in text or "retirement" in text or "farewell" in text:
        visuals.extend(["farewell tribute", "career tribute"])

    if "debut" in text or "first ever" in text or "first world cup" in text:
        visuals.extend(["debut match", "first appearance"])

    if "penalty" in text:
        visuals.append("penalty kick goal")

    if "free kick" in text:
        visuals.append("free kick goal")

    if "red card" in text:
        visuals.append("red card")

    if "save" in text or "goalkeeper" in text:
        visuals.append("goalkeeper save")

    if "top scorer" in text or "golden boot" in text:
        visuals.extend(["golden boot", "top scorer celebration"])

    if "world cup" in text:
        visuals.append("FIFA World Cup")

    if any(w in text for w in ("injury", "injured", "calf", "hamstring", "knock", "out vs", "ruled out", "miss")):
        visuals.extend(["training sideline", "injury treatment", "substitution bench", "medical staff"])

    if any(w in text for w in ("coach", "manager", "tuchel", "deschamps", "scaloni")):
        visuals.extend(["coach press conference", "manager sideline", "team talk"])

    if any(w in text for w in ("celebration", "celebrating", "fans")):
        visuals.extend(["fans celebrating", "supporters stadium"])

    seen: set[str] = set()
    unique: list[str] = []
    for item in visuals:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            unique.append(item)
    return unique[:8]


_SKIP_KEYWORDS = frozenset({"world", "cup", "fifa", "football", "soccer", "the", "and", "for", "with"})


def score_media_relevance(
    title: str,
    entities: StoryEntities,
    query: str = "",
    *,
    cutaway: bool = False,
) -> float:
    """Score how relevant a media file title/caption is to this story (higher = better)."""

    lowered = title.lower()
    if any(skip in lowered for skip in ("logo", "icon", "svg", "coat of arms", "emblem", "signature", "map of")):
        return 0.0

    if cutaway:
        score = 0.0
        for word in re.sub(r"[^\w\s]", " ", query.lower()).split():
            if len(word) > 2 and word in lowered:
                score += 1.0
        for visual in entities.visual_keywords:
            if visual.lower() in query.lower() or query.lower() in visual.lower():
                for word in visual.lower().split():
                    if len(word) > 2 and word in lowered:
                        score += 0.5
        return score

    if entities.primary_player:
        parts = [p.lower() for p in entities.primary_player.split()]
        last = parts[-1]
        first = parts[0]
        if last not in lowered and first not in lowered:
            return 0.0

    score = 0.0
    for kw in entities.keywords():
        if kw in _SKIP_KEYWORDS or len(kw) < 4:
            continue
        if kw in lowered:
            score += 1.0

    for visual in entities.visual_keywords:
        for word in visual.lower().split():
            if len(word) > 2 and word in lowered:
                score += 0.6

    if query:
        for word in re.sub(r"[^\w\s]", " ", query.lower()).split():
            if len(word) > 3 and word in lowered:
                score += 0.4

    return score


def is_cutaway_query(query: str, entities: StoryEntities) -> bool:
    """True when query is a story visual (cake/number/trophy) without the player name."""

    if not entities.primary_player:
        return False
    player_bits = {p.lower() for p in entities.primary_player.split()}
    query_words = set(re.sub(r"[^\w\s]", " ", query.lower()).split())
    if query_words & player_bits:
        return False
    q = query.lower().strip()
    return any(q == visual.lower() or visual.lower() in q for visual in entities.visual_keywords)


def is_relevant_media(title: str, entities: StoryEntities, query: str = "", *, min_score: float = 0.75) -> bool:
    return score_media_relevance(title, entities, query) >= min_score


def _detect_event_context(text: str) -> str:
    if "world cup" in text or "fifa world cup" in text:
        return "World Cup"
    if "champions league" in text:
        return "Champions League"
    if "premier league" in text:
        return "Premier League"
    if "transfer" in text or "signing" in text:
        return "transfer"
    return ""


def build_event_search_queries(
    entities: StoryEntities,
    *,
    title: str = "",
    event_title: str = "",
    script: str = "",
) -> list[str]:
    """Player-first, story-specific search phrases (Messi + age cake, hat trick, etc.)."""

    blob = f"{title} {event_title} {script}".lower()
    ctx = entities.event_context or ("World Cup" if "world cup" in blob else "")
    queries: list[str] = []
    player = entities.primary_player

    if player:
        last_name = player.split()[-1]
        country = PLAYER_COUNTRIES.get(player, "")
        headline_bits = [title, event_title]
        headline_blob = " ".join(headline_bits).lower()
        if title or event_title:
            queries.append(f"{player} {title}".strip())
            queries.append(f"{last_name} {title}".strip())
            if "world cup" in headline_blob:
                queries.append(f"{player} World Cup {last_name}")
                queries.append(f"{last_name} Argentina World Cup" if country == "Argentina" else f"{player} {country} World Cup")
        queries.extend(
            [
                f"{player} training",
                f"{player} warm up football",
                f"{player} walking football",
                f"{player} practice football",
                f"{last_name} training football",
                f"{player} arriving stadium",
                f"{player} tunnel walk",
                player,
                f"{player} football",
                f"{player} soccer player",
                f"{player} football player",
                f"{player} celebrating goal",
                f"{last_name} football",
                f"{last_name} football celebration",
            ]
        )
        if country:
            queries.extend(
                [
                    f"{player} {country} training",
                    f"{last_name} {country} national team training",
                    f"{player} {country}",
                    f"{player} {country} football",
                    f"{last_name} {country} national team",
                ]
            )
        for visual in entities.visual_keywords:
            queries.append(f"{player} {visual}")
            queries.append(f"{last_name} {visual}")
        if ctx:
            queries.append(f"{player} {ctx}")
            if country:
                queries.append(f"{player} {country} {ctx}")
        if entities.teams:
            queries.append(f"{player} {entities.teams[0]} {ctx}".strip())
        if "hat trick" in blob:
            queries.append(f"{player} hat trick celebration")
        if "record" in blob or "history" in blob:
            queries.append(f"{player} world record celebration")
        # Cutaway visuals tied to the story (cake with age number, trophy, etc.).
        for visual in entities.visual_keywords:
            if any(visual.lower().startswith(prefix) for prefix in ("birthday", "number", "golden", "trophy", "hat trick")):
                queries.append(visual)
    else:
        for team in entities.teams[:2]:
            queries.append(f"{team} national football team {ctx}".strip())
            if ctx:
                queries.append(f"{team} {ctx} match")

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        q = re.sub(r"\s+", " ", query).strip()
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        unique.append(q)
    return unique[:24]


def _short_headline(text: str, max_words: int = 8) -> str:
    words = re.sub(r"[^\w\s'-]", " ", text).split()
    return " ".join(words[:max_words]).strip()


def build_media_queries(entities: StoryEntities, *, home_team: str = "", away_team: str = "") -> list[str]:
    queries: list[str] = []

    for player in entities.players:
        queries.extend(
            [
                f"{player} football",
                f"{player} soccer player",
                f"{player} celebrating goal",
            ]
        )

    for team in entities.teams:
        queries.extend(
            [
                f"{team} national football team",
                f"{team} football fans",
                f"{team} soccer team",
            ]
        )

    if home_team.strip():
        queries.insert(0, f"{home_team.strip()} football team")
    if away_team.strip():
        queries.insert(1, f"{away_team.strip()} football team")

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        key = query.lower()
        if key not in seen:
            seen.add(key)
            unique.append(query)

    if unique:
        return unique

    return ["world cup football player", "soccer national team fans"]


_GENERIC_STOCK_MARKERS = (
    "stadium-lights",
    "soccer-ball",
    "football-crowd",
    "football-fans",
    "football-match",
    "soccer-stadium",
    "goalkeeper-save",
    "football-trophy",
    "soccer-player-close-up",  # generic stock, not a named player
)

# Cached downloads that must never appear in a short (unrelated / non-football / news dumps).
_REJECT_PATH_MARKERS = (
    "tommy-robinson", "hooligan", "god-of-war", "godofwar", "minecraft", "fortnite",
    "violence-in-belgium", "marshmello", "jogosdehoje", "televisi-n-p-blica",
    "rise-of-a-legend", "documentary", "podcast", "talk-show", "news-",
    "flip-book", "barracos-de-televis",
)

_STADIUM_BROLL_MARKERS = ("stadium", "crowd", "lights", "atmosphere", "fans", "supporters")


def _path_subject_tokens(path: Path | str) -> str:
    """Normalize a local filename into searchable text (handles wikimedia/getty slugs)."""

    name = Path(path).stem.lower()
    name = name.replace("-", " ").replace("_", " ")
    return re.sub(r"\s+", " ", name).strip()


def score_media_path(path: Path | str, entities: StoryEntities) -> float:
    """Score a downloaded file path by how well it matches story subjects."""

    import media_recency

    text = _path_subject_tokens(path)
    if not text:
        return 0.0

    if not media_recency.is_recent_path(path, unknown_ok=True):
        return 0.0

    if entities.primary_player:
        parts = [p.lower() for p in entities.primary_player.split()]
        last, first = parts[-1], parts[0]
        if last in text or first in text:
            score = 2.0
            if last in text:
                score += 1.0
            if first in text:
                score += 0.5
            country = PLAYER_COUNTRIES.get(entities.primary_player, "")
            if country and country.lower() in text:
                score += 0.5
            broll_markers = (
                "training", "practice", "warm up", "warmup", "walking", "tunnel",
                "arrival", "pitch side", "stretching", "jogging", "session", "unveiling",
            )
            if any(marker in text for marker in broll_markers):
                score += 2.0
            score += media_recency.recency_bonus(text)
            if str(path).lower().endswith((".mp4", ".webm")):
                score += 0.3
            return score

    score = 0.0
    for kw in entities.keywords():
        if kw in _SKIP_KEYWORDS or len(kw) < 4:
            continue
        if kw in text:
            score += 1.0
    if entities.teams:
        for team in entities.teams:
            if team.lower() in text:
                score += 0.5
    if score <= 0:
        return 0.0
    score += media_recency.recency_bonus(text)
    if str(path).lower().endswith((".mp4", ".webm")):
        score += 0.2
    return score


def _is_rejected_path(path: Path | str) -> bool:
    name = Path(path).name.lower()
    return any(marker in name for marker in _REJECT_PATH_MARKERS)


def _is_stadium_broll(path: Path | str) -> bool:
    name = Path(path).name.lower()
    return "pexels-" in name and any(marker in name for marker in _STADIUM_BROLL_MARKERS)


def path_matches_story(path: Path | str, entities: StoryEntities, *, min_score: float = 1.0) -> bool:
    """True when a local file clearly belongs to this story's player/team."""

    if _is_rejected_path(path):
        return False
    p = Path(path)
    if _is_stadium_broll(p):
        return entities.player_focused() or bool(entities.teams)
    score = score_media_path(p, entities)
    if score >= min_score:
        return True
    if entities.player_focused() and _is_archive_clip(p):
        path_text = _path_subject_tokens(p)
        player = entities.primary_player or ""
        parts = [part.lower() for part in player.split() if len(part) > 2]
        if parts and not any(part in path_text for part in parts):
            return False
    if not (_is_archive_clip(p) or _is_trusted_fetched_media(p)):
        return False
    try:
        import archive_fetcher

        path_text = _path_subject_tokens(p)
        return archive_fetcher.is_archive_relevant(path_text, entities, title=path_text, min_prominence=2.0)
    except Exception:  # noqa: BLE001
        return score > 0


def _is_generic_stock(path: Path | str, entities: StoryEntities) -> bool:
    """True for anonymous/wrong-player Pexels clips."""

    name = str(path).lower()
    if "pexels-" not in name:
        return False
    if _is_stadium_broll(path):
        return False
    if entities.player_focused() or entities.has_subjects():
        return not path_matches_story(path, entities, min_score=0.5)
    return any(marker in name for marker in _GENERIC_STOCK_MARKERS)


def _is_trusted_fetched_media(path: Path | str) -> bool:
    """Wikimedia, Internet Archive, or Getty — fetched for this story."""

    name = Path(path).name.lower()
    return name.startswith(("wikimedia-", "archive-", "getty-"))


def _is_archive_clip(path: Path | str) -> bool:
    parts = Path(path).parts
    return "archive" in parts or str(path).startswith("archive-")


def filter_media_paths(paths: list, entities: StoryEntities) -> list:
    matched = []
    for path in paths:
        if _is_rejected_path(path):
            continue
        if _is_generic_stock(path, entities):
            continue
        if not path_matches_story(path, entities, min_score=0.75):
            continue
        matched.append(path)
    return matched


def rank_media_paths(paths: list, entities: StoryEntities) -> list:
    """Filter to subject-relevant files and sort best match first (videos preferred)."""

    scored: list[tuple[float, Path]] = []
    for path in paths:
        p = Path(path)
        if _is_rejected_path(p) or not path_matches_story(p, entities, min_score=0.75):
            continue
        score = score_media_path(p, entities)
        if _is_stadium_broll(p):
            score = max(score, 0.4)
        if p.suffix.lower() in {".mp4", ".webm", ".mov"}:
            score += 1.5
        if _is_archive_clip(p):
            try:
                import archive_fetcher

                path_text = _path_subject_tokens(p)
                tier, archive_score = archive_fetcher.score_archive_relevance(path_text, entities, title=path_text)
                score = max(score, 0.0) + (6.0 - tier) + archive_score
                if archive_fetcher._has_player_broll(path_text):
                    score += 3.0
            except Exception:  # noqa: BLE001
                continue
        elif score <= 0:
            continue
        scored.append((score, p))

    scored.sort(key=lambda item: item[0], reverse=True)
    seen: set[str] = set()
    ranked: list[Path] = []
    for _, path in scored:
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            continue
        seen.add(key)
        ranked.append(path)
    return ranked


def partition_story_media(paths: list[Path], entities: StoryEntities) -> tuple[list[Path], list[Path]]:
    """Split subject-matched assets from generic stadium b-roll filler."""

    subject: list[Path] = []
    broll: list[Path] = []
    for path in paths:
        if _is_stadium_broll(path):
            broll.append(path)
        elif path_matches_story(path, entities, min_score=0.75):
            subject.append(path)
    return subject, broll
