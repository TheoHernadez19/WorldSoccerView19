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


MIN_UNIQUE_PHOTOS = 4
MIN_UNIQUE_VIDEOS = 1
TARGET_UNIQUE_PHOTOS = 4
TARGET_UNIQUE_VIDEOS = 2
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v", ".ogv"}


def video_fingerprint(path: Path | str) -> str:
    """Same clip often appears under multiple query-based filenames."""

    name = Path(path).name.lower()
    match = re.search(r"file-[^.-]+-([a-f0-9]{6})", name)
    if match:
        return f"vid-{match.group(1)}"
    match = re.search(r"-([a-f0-9]{6})\.(mp4|webm|mov|mkv)$", name)
    if match:
        return f"vid-{match.group(1)}"
    return str(Path(path).resolve())


def dedupe_unique_videos(videos: list[Path]) -> list[Path]:
    unique: list[Path] = []
    seen: set[str] = set()
    for path in videos:
        key = video_fingerprint(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def prepare_subject_visuals(
    paths: list[Path],
    entities: "StoryEntities",
    *,
    script: str = "",
    min_photos: int = MIN_UNIQUE_PHOTOS,
    max_videos: int = TARGET_UNIQUE_VIDEOS,
) -> tuple[list[Path], list[Path]]:
    """Return deduped subject videos/photos ranked best-first."""

    ranked = rank_media_paths(paths, entities, script=script)
    videos = dedupe_unique_videos([p for p in ranked if p.suffix.lower() in VIDEO_EXTS])
    photos = dedupe_unique_photos([p for p in ranked if p.suffix.lower() not in VIDEO_EXTS])
    photo_cap = max(min_photos, TARGET_UNIQUE_PHOTOS)
    return videos[:max_videos], photos[:photo_cap]


def count_unique_visuals(
    paths: list[Path],
    entities: "StoryEntities",
    *,
    script: str = "",
) -> tuple[int, int]:
    videos, photos = prepare_subject_visuals(paths, entities, script=script, min_photos=999, max_videos=99)
    return len(videos), len(photos)


def visual_rubric_issues(
    paths: list[Path],
    entities: "StoryEntities",
    *,
    script: str = "",
) -> list[str]:
    """Return rubric violations: need 4 unique photos + 1 video, all script-matched."""

    script = str(script or "")
    matched = filter_story_visuals(paths, entities, script=script)
    vcount, pcount = count_unique_visuals(matched, entities, script=script)
    issues: list[str] = []
    if pcount < MIN_UNIQUE_PHOTOS:
        issues.append(
            f"need {MIN_UNIQUE_PHOTOS} unique script-matched photos, have {pcount}"
        )
    if vcount < MIN_UNIQUE_VIDEOS:
        issues.append(
            f"need {MIN_UNIQUE_VIDEOS} script-matched video clip(s), have {vcount}"
        )
    return issues


def visuals_meet_rubric(
    paths: list[Path],
    entities: "StoryEntities",
    *,
    script: str = "",
) -> bool:
    return not visual_rubric_issues(paths, entities, script=script)


def validate_post_clips(
    clips_path: Path | str,
    post: dict,
    *,
    spec: dict | None = None,
) -> list[str]:
    """Validate a generated clips manifest for rubric + football relevance."""

    import json

    import approval as ap

    path = Path(clips_path)
    if not path.exists():
        return [f"missing clips manifest: {path.name}"]
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return [f"invalid clips manifest: {exc}"]

    if spec is None:
        spec = ap.post_to_video_spec(post)
    entities = entities_from_spec(spec)
    script = str(ap.public_field(post, "script", "") or "")

    visual_paths = [
        Path(item["path"])
        for item in manifest.get("visuals", [])
        if item.get("path")
    ]
    if not visual_paths:
        return ["no visuals in clips manifest"]

    issues = list(visual_rubric_issues(visual_paths, entities, script=script))
    issues.extend(subject_coverage_issues(visual_paths, entities, script=script))
    for visual in visual_paths:
        text = _path_subject_tokens(visual)
        if is_non_football_visual(text):
            issues.append(f"non-football visual: {visual.name}")
        elif not is_story_visual(visual, entities, script=script):
            issues.append(f"off-script visual: {visual.name}")
    return issues


def subject_coverage_issues(
    paths: list[Path],
    entities: "StoryEntities",
    *,
    script: str = "",
) -> list[str]:
    """Ensure each story subject (player/team) appears via flag, player, coach, or team media."""

    script = str(script or "")
    matched = filter_story_visuals(paths, entities, script=script)
    if not matched:
        return []

    issues: list[str] = []
    script_l = script.lower()

    script_teams = [
        t for t in entities.teams
        if any(alias in script_l for alias in team_aliases(t))
    ] or list(entities.teams)

    script_players = [
        p for p in entities.players
        if p.split()[-1].lower() in script_l or p.lower() in script_l
    ]
    if entities.primary_player and entities.primary_player not in script_players:
        if (
            entities.primary_player.split()[-1].lower() in script_l
            or entities.primary_player.lower() in script_l
        ):
            script_players.insert(0, entities.primary_player)

    for team in script_teams[:3]:
        team_entities = StoryEntities(teams=[team], event_context=entities.event_context)
        covered = any(
            _is_story_flag_path(path, team_entities)
            or text_matches_team(_path_subject_tokens(path), team_entities)
            for path in matched
        )
        if not covered:
            issues.append(
                f"need visual for {team} (flag, players, coach, or national team)"
            )

    for player in script_players[:2]:
        country = PLAYER_COUNTRIES.get(player, "")
        player_entities = StoryEntities(
            players=[player],
            teams=[country] if country else [],
            primary_player=player,
        )
        covered = any(
            text_matches_player(_path_subject_tokens(path), player_entities)
            or (
                country
                and (
                    _is_story_flag_path(path, StoryEntities(teams=[country]))
                    or text_matches_team(
                        _path_subject_tokens(path), StoryEntities(teams=[country])
                    )
                )
            )
            for path in matched
        )
        if not covered:
            label = f"{player}" + (f" / {country} flag" if country else "")
            issues.append(f"need visual for {label}")

    return issues


def ensure_story_flags(entities: "StoryEntities", images_dir: Path) -> list[Path]:
    """Download national flags for story teams and player countries."""

    try:
        import wikimedia_fetcher
    except ImportError:
        return []

    images_dir.mkdir(parents=True, exist_ok=True)
    teams: list[str] = list(entities.teams)
    if entities.primary_player:
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and country not in teams:
            teams.append(country)
    for player in entities.players:
        country = PLAYER_COUNTRIES.get(player, "")
        if country and country not in teams:
            teams.append(country)

    flags: list[Path] = []
    for team in teams[:4]:
        flag = wikimedia_fetcher._fetch_flag(team, images_dir)  # noqa: SLF001
        if flag and flag not in flags:
            flags.append(flag)
    return flags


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
    "Folarin Balogun": "USA",
    "Son Heung-Min": "South Korea",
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
    "balogun": "Folarin Balogun",
    "folarin balogun": "Folarin Balogun",
    "son heung-min": "Son Heung-Min",
    "son heung min": "Son Heung-Min",
    "heung-min": "Son Heung-Min",
    "son": "Son Heung-Min",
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

_SKIP_PERSON_WORDS = frozenset({
    "world", "cup", "fifa", "president", "trump", "american", "united", "states",
    "world cup", "group", "match", "final", "league", "coach", "manager", "team",
    "power", "rankings", "brand", "nike", "adidas", "post", "today", "breaking",
    "los", "angeles", "london", "paris", "miami", "dallas", "stadium", "sofi",
})

_CITY_NAME_PREFIXES = (
    "los ",
    "san ",
    "new ",
    "las ",
    "saint ",
    "st ",
)

_USA_PATTERNS = (
    r"\bunited states\b",
    r"\busmnt\b",
    r"\bu\.s\.\b",
    r"\bu\.s\b",
    r"\bthe us\b",
    r"\bus world cup\b",
    r"\bworld cup star who couldn't be an american\b",
    r"\bamerican under\b",
    r"\bpower rankings after one game: u\.s\b",
)


def _infer_teams_from_text(lowered: str) -> list[str]:
    teams: list[str] = []
    if any(re.search(pattern, lowered) for pattern in _USA_PATTERNS):
        _add_team(teams, "USA")
    if re.search(r"\bamerican\b", lowered) and "world cup" in lowered:
        _add_team(teams, "USA")
    return teams


def _extract_script_players(blob: str) -> list[str]:
    found: list[str] = []
    blob_l = blob.lower()
    for key in _SORTED_PLAYER_KEYS:
        if key in blob_l:
            name = PLAYER_NAMES[key]
            if name not in found:
                found.append(name)
    for match in re.finditer(r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*-[A-Z][a-z]+)\b", blob):
        raw = match.group(1)
        canonical = PLAYER_NAMES.get(raw.lower().replace("-", " "), "")
        if canonical and canonical not in found:
            found.append(canonical)
    for first, last in re.findall(r"\b([A-Z][a-z]{2,})\s+([A-Z][a-z]{2,})\b", blob):
        if first.lower() in _SKIP_PERSON_WORDS or last.lower() in _SKIP_PERSON_WORDS:
            continue
        if re.search(rf"\b{re.escape(first)}\s+{re.escape(last)}-", blob):
            continue
        name = f"{first} {last}"
        name_l = name.lower()
        if any(name_l.startswith(prefix) for prefix in _CITY_NAME_PREFIXES):
            continue
        if any(re.search(rf"\b{re.escape(token)}\b", name_l) for token in _SORTED_TEAMS):
            continue
        if name not in found:
            found.append(name)
    for last in re.findall(
        r"\b([A-Z][a-z]{3,})\s+(?:scored|scores|saved|assisted|netted|struck|header|equaliz)",
        blob,
    ):
        if last.lower() in _SKIP_PERSON_WORDS:
            continue
        if any(re.search(rf"\b{re.escape(token)}\b", last.lower()) for token in _SORTED_TEAMS):
            continue
        if last not in found:
            found.append(last)
    return found[:3]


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

    def team_focused(self) -> bool:
        """Story is about national/club teams, not a single named player."""

        return bool(self.teams) and not self.primary_player


def _extract_core_entities(
    blob: str,
    *,
    home_team: str = "",
    away_team: str = "",
) -> StoryEntities:
    lowered = blob.lower().replace("hat-trick", "hat trick")

    players: list[str] = []
    for key in _SORTED_PLAYER_KEYS:
        if key in lowered:
            name = PLAYER_NAMES[key]
            if name not in players:
                players.append(name)

    for name in _extract_script_players(blob):
        canonical = PLAYER_NAMES.get(name.lower(), name)
        if canonical not in players:
            players.append(canonical)

    teams: list[str] = []
    for token in _SORTED_TEAMS:
        if re.search(rf"\b{re.escape(token)}\b", lowered):
            display = TEAM_DISPLAY.get(token, token.title())
            _add_team(teams, display)

    for inferred in _infer_teams_from_text(lowered):
        _add_team(teams, inferred)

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

    return StoryEntities(players=players[:3], teams=teams[:4])


def _merge_entity_fields(base: StoryEntities, extra: StoryEntities) -> StoryEntities:
    players = list(base.players)
    for player in extra.players:
        if player not in players:
            players.append(player)
    teams = list(base.teams)
    for team in extra.teams:
        if team not in teams:
            teams.append(team)
    return StoryEntities(
        players=players[:3],
        teams=teams[:4],
        event_context=base.event_context or extra.event_context,
        visual_keywords=base.visual_keywords or extra.visual_keywords,
        primary_player=base.primary_player or extra.primary_player,
    )


def _attach_player_countries(entities: StoryEntities) -> None:
    for player in list(entities.players):
        country = PLAYER_COUNTRIES.get(player, "")
        if country:
            _add_team(entities.teams, country)
    if entities.primary_player:
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country:
            _add_team(entities.teams, country)


def _sanitize_primary_player(entities: StoryEntities) -> None:
    """Drop city/venue false positives when the story is team-focused."""

    player = (entities.primary_player or "").strip()
    if not player:
        return
    known = set(PLAYER_NAMES.values()) | set(PLAYER_COUNTRIES.keys())
    if player in known:
        return
    if entities.teams:
        entities.primary_player = ""
        entities.players = [name for name in entities.players if name != player]


def extract_media_entities(
    *,
    script: str = "",
    title: str = "",
    hook: str = "",
    event_title: str = "",
    hashtags: list[str] | None = None,
    home_team: str = "",
    away_team: str = "",
) -> StoryEntities:
    """Script-first subjects for media fetch + Reel validation."""

    script_blob = (script or "").strip()
    headline = " ".join(part for part in (title, event_title, hook) if part)

    core = (
        _extract_core_entities(script_blob, home_team=home_team, away_team=away_team)
        if script_blob
        else StoryEntities()
    )
    _attach_player_countries(core)

    if not core.has_subjects() and headline:
        core = _merge_entity_fields(
            core,
            _extract_core_entities(headline, home_team=home_team, away_team=away_team),
        )
        _attach_player_countries(core)

    context_blob = f"{script_blob} {headline}".lower()
    core.event_context = _detect_event_context(context_blob)
    core.visual_keywords = _extract_visual_keywords((script_blob or headline).lower())

    if script_blob:
        script_l = script_blob.lower()
        for player in core.players:
            last = player.split()[-1].lower()
            if last in script_l or player.lower() in script_l:
                core.primary_player = player
                break
        if not core.primary_player and core.players:
            core.primary_player = core.players[0]
    else:
        core.primary_player = _primary_player(title or event_title, context_blob, core.players)
        if not core.primary_player and core.players:
            core.primary_player = core.players[0]

    _sanitize_primary_player(core)
    return core


def entities_from_spec(spec) -> StoryEntities:
    """Media entities derived from the short's narration script."""

    return extract_media_entities(
        script=str(getattr(spec, "script", "") or ""),
        title=str(getattr(spec, "title", "") or ""),
        event_title=str(getattr(spec, "event_title", "") or ""),
        hook=str(getattr(spec, "hook", "") or ""),
        hashtags=list(getattr(spec, "hashtags", []) or []),
        home_team=str(getattr(spec, "home_team", "") or ""),
        away_team=str(getattr(spec, "away_team", "") or ""),
    )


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
    core = _extract_core_entities(blob, home_team=home_team, away_team=away_team)
    _attach_player_countries(core)
    lowered = blob.lower().replace("hat-trick", "hat trick")
    core.event_context = _detect_event_context(lowered)
    core.visual_keywords = _extract_visual_keywords(lowered)
    core.primary_player = _primary_player(title or event_title, lowered, core.players)
    if not core.primary_player and core.players:
        for name in core.players:
            if name.lower() in lowered or name.split()[-1].lower() in lowered:
                core.primary_player = name
                break
        if not core.primary_player:
            core.primary_player = core.players[0]
    return core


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

    if re.search(r"\b(?:injury|injured|calf|hamstring|ruled out)\b", text):
        visuals.extend(["training sideline", "injury treatment", "substitution bench", "medical staff"])
    if re.search(r"\bout vs\b", text):
        visuals.extend(["training sideline", "substitution bench"])

    if re.search(r"\b(?:gk|goalkeeper|keeper)\b", text) or " gaffe" in text:
        visuals.extend(["goalkeeper save", "goalkeeper error", "goalkeeper football"])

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

_SOCCER_TEXT_MARKERS = (
    "soccer", "football", "futbol", "fifa", "world cup", "goalkeeper", "striker",
    "midfielder", "penalty", "national team", "national football", "football team",
    "soccer team", "selección", "selecao", "pitch", "stadium", "supporters",
    "fans", "match", "goal", "keeper", "winger", "uefa", "mls", "premier league",
)

_STRONG_FOOTBALL_MARKERS = (
    "soccer", "football", "futbol", "fifa", "world cup", "national team",
    "national football", "football team", "soccer team", "uefa", "premier league",
)

# Non-football sports and gym content that must never appear in shorts.
_NON_FOOTBALL_VISUAL_MARKERS = (
    "weightlift", "powerlift", "bodybuild", "crossfit", "dumbbell", "barbell",
    "bench press", "deadlift", "snatch", "clean and jerk", "strongman",
    "gym ", " gym", "workout", "fitness center", "muscle", "bodybuilder",
    "basketball", "nba", "wnba", "slam dunk", "baseball", "mlb", "home run",
    "cricket", "wicket", "batsman", "bowler", "ipl", "rugby", "scrum",
    "tennis", "wimbledon", "atp", "golf", "pga", "nhl", "hockey puck",
    " ice hockey", "ice hockey", " hockey ", "hockey game", "stanley cup",
    "volleyball", "handball", "swimming", "diving", "gymnast", "track and field",
    "marathon", "cycling", "tour de france", "formula 1", " nascar", "motogp",
    "ufc", " mma", "wrestling", "boxing match", "title fight", "darts", "snooker",
    "american football", "nfl", "touchdown", "quarterback", "gridiron",
    "skiing", "snowboard", "surfing", "skateboard", "lacrosse", "field hockey",
    "table tennis", "badminton", "squash", "curling", "biathlon",
)

_TEAM_ALIASES: dict[str, tuple[str, ...]] = {
    "south korea": ("south korea", "korea republic", "korean", "korea", "taeguk"),
    "mexico": ("mexico", "mexican", "méxico", "el tri"),
    "usa": ("usa", "united states", "usmnt", "american", "u s", "u.s"),
    "argentina": ("argentina", "argentine", "albiceleste"),
    "brazil": ("brazil", "brazilian", "brasil"),
    "england": ("england", "english", "three lions"),
    "france": ("france", "french", "les bleus"),
    "usa": ("usa", "united states", "usmnt", "american"),
    "canada": ("canada", "canadian"),
    "japan": ("japan", "japanese"),
    "germany": ("germany", "german", "deutschland"),
    "spain": ("spain", "spanish", "españa", "espana"),
    "portugal": ("portugal", "portuguese"),
}


def team_aliases(team: str) -> list[str]:
    key = team.strip().lower()
    aliases = list(_TEAM_ALIASES.get(key, (key,)))
    if team.strip() and team.strip().lower() not in aliases:
        aliases.insert(0, team.strip().lower())
    return aliases


def text_matches_team(text: str, entities: StoryEntities) -> bool:
    """True when text references at least one story team (not generic world-cup noise)."""

    if not entities.teams:
        return True
    lowered = text.lower()
    for team in entities.teams:
        for alias in team_aliases(team):
            if len(alias) < 3:
                continue
            if re.search(rf"\b{re.escape(alias)}\b", lowered) or alias in lowered:
                return True
    return False


def is_soccer_related_text(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _SOCCER_TEXT_MARKERS)


def is_non_football_visual(text: str) -> bool:
    """True when path/title text clearly describes another sport or gym content."""

    lowered = (text or "").lower()
    if not lowered:
        return False
    try:
        from scoring import is_excluded_sport

        if is_excluded_sport(lowered):
            return True
    except ImportError:
        pass
    if any(marker in lowered for marker in _NON_FOOTBALL_VISUAL_MARKERS):
        return True
    has_clear_football = any(
        marker in lowered
        for marker in ("national football", "football team", "fifa world cup", "world cup match")
    )
    if "army" in lowered and not has_clear_football:
        return True
    if any(token in lowered for token in (" olympic", "olympics ", " athlete", " fitness", " workout")):
        if not any(marker in lowered for marker in _STRONG_FOOTBALL_MARKERS):
            return True
    return False


def has_football_visual_context(text: str, entities: StoryEntities) -> bool:
    """Photos and clips must clearly be football/soccer — team name alone is not enough."""

    lowered = (text or "").lower()
    if not lowered or is_non_football_visual(lowered):
        return False
    if any(marker in lowered for marker in _STRONG_FOOTBALL_MARKERS):
        return True
    if entities.primary_player and text_matches_player(lowered, entities):
        if is_soccer_related_text(lowered):
            return True
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and country.lower() in lowered:
            return True
    if entities.teams:
        for team in entities.teams:
            for alias in team_aliases(team):
                if len(alias) >= 3 and alias in lowered:
                    return any(marker in lowered for marker in _STRONG_FOOTBALL_MARKERS)
    return False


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
        player_in_title = last in lowered or first in lowered
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        team_media_ok = bool(country) and text_matches_team(
            lowered, StoryEntities(teams=[country]),
        )
        if not player_in_title and not team_media_ok:
            return 0.0

    if entities.team_focused() and not text_matches_team(lowered, entities):
        return 0.0

    score = 0.0
    if entities.teams:
        for team in entities.teams:
            for alias in team_aliases(team):
                if alias in lowered:
                    score += 2.0
                    break

    for kw in entities.keywords():
        if kw in _SKIP_KEYWORDS or len(kw) < 4:
            continue
        if kw in lowered:
            score += 0.5

    for visual in entities.visual_keywords:
        for word in visual.lower().split():
            if len(word) > 2 and word in lowered:
                score += 0.4

    if query:
        for word in re.sub(r"[^\w\s]", " ", query.lower()).split():
            if len(word) > 3 and word in lowered:
                score += 0.3

    if entities.team_focused() and not is_soccer_related_text(lowered):
        score *= 0.25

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
        teams = entities.teams[:3]
        for team in teams:
            queries.extend(
                [
                    f"{team} national football team {ctx}".strip(),
                    f"{team} football team",
                    f"{team} soccer team",
                    f"{team} football players",
                    f"{team} national team training",
                    f"{team} football fans stadium",
                ]
            )
            if ctx:
                queries.extend(
                    [
                        f"{team} {ctx} match",
                        f"{team} {ctx} football",
                        f"{team} {ctx} goal",
                    ]
                )
        if "goalkeeper" in blob or re.search(r"\bgk\b", blob) or " gaffe" in blob:
            for team in teams:
                queries.append(f"{team} goalkeeper football")
                queries.append(f"{team} goalkeeper save")
        if len(teams) >= 2:
            t0, t1 = teams[0], teams[1]
            queries.extend(
                [
                    f"{t0} vs {t1} football",
                    f"{t0} {t1} {ctx} football".strip(),
                    f"{t0} vs {t1} {ctx} match".strip(),
                    f"{t1} vs {t0} national team football",
                ]
            )
        queries.extend(build_media_queries(entities))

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
    "football-player-close",
    "soccer-player-training",
    "football-training",
)

# Anonymous Pexels — never valid alone for a named player/team story.
_ANONYMOUS_PEXELS_MARKERS = _GENERIC_STOCK_MARKERS + (
    "soccer-player",
    "football-player",
    "player-close-up",
    "warm-up-football",
    "football-match-generic",
)

# Cached downloads that must never appear in a short (unrelated / non-football / news dumps).
_REJECT_PATH_MARKERS = (
    "tommy-robinson", "hooligan", "god-of-war", "godofwar", "minecraft", "fortnite",
    "violence-in-belgium", "marshmello", "jogosdehoje", "televisi-n-p-blica",
    "rise-of-a-legend", "documentary", "podcast", "talk-show", "news-",
    "flip-book", "barracos-de-televis", "disbanding", "parliament", "politics",
    "protest", "election", "military", "war ", "battlefield",
    "weightlift", "powerlift", "bodybuild", "crossfit", "dumbbell", "barbell",
    "bench-press", "deadlift", "strongman", "bodybuilder", "gym-", "-gym",
    "workout", "basketball", "volleyball", "baseball", "cricket", "rugby",
    "wrestling", "wrestler", "tennis", "golf", "nfl-", "nba-", "nhl-",
    "hockey", "ice-hockey", "ice_hockey",
    "marathon", "triathlon", "gymnast", "swimming", "diving", "skiing",
    "motocross", "nascar", "olympic-weight", "clean-and-jerk",
)

_STADIUM_BROLL_MARKERS = ("stadium", "crowd", "lights", "atmosphere", "fans", "supporters")


def text_matches_player(text: str, entities: StoryEntities) -> bool:
    player = entities.primary_player
    if not player:
        return False
    parts = [p.lower() for p in player.split() if p]
    lowered = text.lower()
    return parts[-1] in lowered or (len(parts[0]) > 2 and parts[0] in lowered)


def _story_flag_codes(entities: StoryEntities) -> set[str]:
    try:
        from wikimedia_fetcher import COUNTRY_CODES
    except ImportError:
        return set()

    codes: set[str] = set()
    teams = list(entities.teams)
    if entities.primary_player:
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and country not in teams:
            teams.append(country)
    for team in teams:
        team_l = team.lower().strip()
        for name, code in COUNTRY_CODES.items():
            if name == team_l or name in team_l or team_l in name:
                codes.add(code.replace("-", "_"))
                break
    return codes


def _is_story_flag_path(path: Path | str, entities: StoryEntities) -> bool:
    name = Path(path).name.lower()
    if not name.startswith("flag-"):
        return False
    code = name[5:].rsplit(".", 1)[0]
    return code in _story_flag_codes(entities)


def _allowed_player_tokens(entities: StoryEntities) -> set[str]:
    tokens: set[str] = set()
    names = list(entities.players)
    if entities.primary_player and entities.primary_player not in names:
        names.insert(0, entities.primary_player)
    for player in names:
        for part in player.lower().split():
            if len(part) > 2:
                tokens.add(part)
        for key, canonical in PLAYER_NAMES.items():
            if canonical.lower() == player.lower() or key in player.lower():
                tokens.add(key)
                tokens.add(canonical.split()[-1].lower())
    return tokens


def _allowed_team_aliases(entities: StoryEntities) -> set[str]:
    aliases: set[str] = set()
    teams = list(entities.teams)
    for player in entities.players:
        country = PLAYER_COUNTRIES.get(player, "")
        if country and country not in teams:
            teams.append(country)
    if entities.primary_player:
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and country not in teams:
            teams.append(country)
    for team in teams:
        aliases.update(team_aliases(team))
    return aliases


def path_conflicts_with_story(path_text: str, entities: StoryEntities) -> bool:
    """True when the file clearly depicts a different player/team than this story."""

    if not entities.has_subjects():
        return False

    text = path_text.lower()
    allowed_players = _allowed_player_tokens(entities)
    allowed_teams = _allowed_team_aliases(entities)

    for key, full_name in PLAYER_NAMES.items():
        last = full_name.split()[-1].lower()
        if key not in text and last not in text:
            continue
        if key in allowed_players or last in allowed_players:
            continue
        if full_name.lower() in {p.lower() for p in entities.players}:
            continue
        if entities.primary_player and full_name.lower() == entities.primary_player.lower():
            continue
        return True

    for team_label in set(WORLD_CUP_TEAMS_TO_TRACK) | set(_TEAM_ALIASES):
        display = TEAM_DISPLAY.get(team_label, team_label.title())
        for alias in team_aliases(display):
            if len(alias) < 3 or alias not in text:
                continue
            if alias in allowed_teams:
                continue
            return True
    return False


def build_script_media_queries(entities: StoryEntities, script: str = "") -> list[str]:
    """Search phrases anchored to what the narration actually says."""

    script = (script or "").strip()
    script_l = script.lower()
    ctx = entities.event_context or "World Cup"
    queries: list[str] = []

    script_players = [
        p for p in entities.players
        if p.split()[-1].lower() in script_l or p.lower() in script_l
    ]
    script_teams = [
        t for t in entities.teams
        if any(alias in script_l for alias in team_aliases(t))
    ]
    if not script_players:
        script_players = list(entities.players)
    if not script_teams:
        script_teams = list(entities.teams)

    for player in script_players[:2]:
        last = player.split()[-1]
        queries.extend(
            [
                f"{player} football",
                f"{player} soccer",
                f"{last} {ctx} football",
                f"{player} {ctx}",
            ]
        )
        country = PLAYER_COUNTRIES.get(player, "")
        if country:
            queries.extend(
                [
                    f"{player} {country} football",
                    f"{country} national football team {ctx}",
                ]
            )

    for team in script_teams[:3]:
        queries.extend(
            [
                f"{team} national football team",
                f"{team} football team {ctx}",
                f"{team} soccer team",
                f"{team} football players",
            ]
        )

    if len(script_teams) >= 2:
        queries.append(f"{script_teams[0]} vs {script_teams[1]} football")

    for visual in entities.visual_keywords[:4]:
        if script_l and any(word in script_l for word in visual.lower().split() if len(word) > 3):
            queries.append(f"{visual} football")

    seen: set[str] = set()
    unique: list[str] = []
    for query in queries:
        q = re.sub(r"\s+", " ", query).strip()
        if q and q.lower() not in seen:
            seen.add(q.lower())
            unique.append(q)
    return unique[:20]


def path_matches_script(path_text: str, entities: StoryEntities, script: str) -> bool:
    """True when the asset matches a player/team named in the narration script."""

    script = (script or "").strip()
    if not script:
        return True

    script_l = script.lower()
    script_players = [
        p for p in entities.players
        if p.split()[-1].lower() in script_l or p.lower() in script_l
    ]
    script_teams = [
        t for t in entities.teams
        if any(alias in script_l for alias in team_aliases(t))
    ]

    for player in script_players:
        country = PLAYER_COUNTRIES.get(player, "")
        if country and country not in script_teams:
            script_teams.append(country)

    if script_players:
        player_entities = StoryEntities(
            players=script_players,
            teams=script_teams,
            primary_player=script_players[0],
        )
        if text_matches_player(path_text, player_entities):
            return True
        country = PLAYER_COUNTRIES.get(script_players[0], "")
        if country and text_matches_team(path_text, StoryEntities(teams=[country])):
            return True

    if script_teams and text_matches_team(path_text, StoryEntities(teams=script_teams)):
        return True

    if not script_players and not script_teams:
        return text_matches_player(path_text, entities) or text_matches_team(path_text, entities)

    return False


def min_visual_match_score(entities: StoryEntities, *, is_photo: bool = False) -> float:
    if entities.player_focused():
        base = 1.25
    elif entities.team_focused():
        base = 1.5
    else:
        base = 0.75
    if is_photo:
        base += 0.35
    return base


def is_story_visual(
    path: Path | str,
    entities: StoryEntities,
    *,
    script: str = "",
    min_score: float | None = None,
) -> bool:
    """Strict gate — every photo/clip must match the short's script subjects."""

    if _is_rejected_path(path):
        return False

    if not entities.has_subjects():
        return False

    p = Path(path)
    path_text = _path_subject_tokens(p)

    if path_conflicts_with_story(path_text, entities):
        return False

    if is_non_football_visual(path_text):
        return False

    if _is_story_flag_path(p, entities):
        return True

    if _is_anonymous_pexels(p) and not _visual_matches_subject(p, entities):
        return False

    if script and not path_matches_script(path_text, entities, script):
        return False

    is_video = p.suffix.lower() in {".mp4", ".webm", ".mov", ".m4v"}
    is_photo = p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif"}

    if not has_football_visual_context(path_text, entities):
        return False

    if entities.player_focused():
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        player_ok = text_matches_player(path_text, entities)
        country_ok = bool(country) and text_matches_team(path_text, StoryEntities(teams=[country]))
        if not player_ok and not country_ok:
            return False
    elif entities.team_focused() and not text_matches_team(path_text, entities):
        return False

    if _is_stadium_broll(p):
        if entities.team_focused():
            return False
        if not text_matches_player(path_text, entities) and not text_matches_team(path_text, entities):
            return False

    threshold = min_score if min_score is not None else min_visual_match_score(
        entities, is_photo=is_photo and not is_video,
    )
    return score_media_path(p, entities) >= threshold


def filter_story_visuals(paths: list, entities: StoryEntities, *, script: str = "") -> list[Path]:
    """Keep only paths that pass the strict script-visual gate."""

    matched: list[Path] = []
    for path in paths:
        if _is_generic_stock(path, entities, script=script):
            continue
        if is_story_visual(path, entities, script=script):
            matched.append(Path(path))
    return matched


def _path_subject_tokens(path: Path | str) -> str:
    """Normalize a local filename into searchable text (handles wikimedia/getty slugs)."""

    name = Path(path).stem.lower()
    name = name.replace("-", " ").replace("_", " ")
    return re.sub(r"\s+", " ", name).strip()


def score_media_path(path: Path | str, entities: StoryEntities) -> float:
    """Score a downloaded file path by how well it matches story subjects."""

    import media_recency

    p = Path(path)
    if _is_story_flag_path(p, entities):
        return 1.5

    text = _path_subject_tokens(path)
    if not text:
        return 0.0

    if is_non_football_visual(text):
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
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and text_matches_team(text, StoryEntities(teams=[country])):
            score = 2.5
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
            for alias in team_aliases(team):
                if alias in text:
                    score += 2.5
                    break
    if score <= 0:
        return 0.0
    if entities.team_focused() and not is_soccer_related_text(text):
        return 0.0
    score += media_recency.recency_bonus(text)
    if str(path).lower().endswith((".mp4", ".webm")):
        score += 0.2
    return score


def _is_rejected_path(path: Path | str) -> bool:
    name = Path(path).name.lower()
    return any(marker in name for marker in _REJECT_PATH_MARKERS)


def _is_anonymous_pexels(path: Path | str) -> bool:
    name = Path(path).name.lower()
    if "pexels-" not in name:
        return False
    return any(marker in name for marker in _ANONYMOUS_PEXELS_MARKERS)


def _visual_matches_subject(path: Path | str, entities: StoryEntities) -> bool:
    """True when path shows a story player, team, coach mention, or national flag."""

    p = Path(path)
    if _is_story_flag_path(p, entities):
        return True
    text = _path_subject_tokens(p)
    if entities.primary_player and text_matches_player(text, entities):
        return True
    if entities.teams and text_matches_team(text, entities):
        return True
    for player in entities.players:
        if text_matches_player(text, StoryEntities(players=[player], primary_player=player)):
            return True
        country = PLAYER_COUNTRIES.get(player, "")
        if country and text_matches_team(text, StoryEntities(teams=[country])):
            return True
    if entities.primary_player:
        country = PLAYER_COUNTRIES.get(entities.primary_player, "")
        if country and text_matches_team(text, StoryEntities(teams=[country])):
            return True
    return False


def _is_stadium_broll(path: Path | str) -> bool:
    name = Path(path).name.lower()
    return "pexels-" in name and any(marker in name for marker in _STADIUM_BROLL_MARKERS)


def path_matches_story(
    path: Path | str,
    entities: StoryEntities,
    *,
    script: str = "",
    min_score: float = 1.0,
) -> bool:
    """True when a local file clearly belongs to this story's player/team."""

    if min_score != 1.0:
        return is_story_visual(path, entities, script=script, min_score=min_score)
    return is_story_visual(path, entities, script=script)


def _is_generic_stock(path: Path | str, entities: StoryEntities, *, script: str = "") -> bool:
    """True for anonymous/wrong-player Pexels clips."""

    name = str(path).lower()
    if "pexels-" not in name:
        return False
    if _is_stadium_broll(path):
        return False
    if entities.team_focused() or entities.player_focused():
        if _is_anonymous_pexels(path) and not _visual_matches_subject(path, entities):
            return True
        return not path_matches_story(path, entities, script=script, min_score=1.25)
    return any(marker in name for marker in _GENERIC_STOCK_MARKERS)


def _is_trusted_fetched_media(path: Path | str) -> bool:
    """Wikimedia, Internet Archive, or Getty — fetched for this story."""

    name = Path(path).name.lower()
    return name.startswith(("wikimedia-", "archive-", "getty-"))


def _is_archive_clip(path: Path | str) -> bool:
    parts = Path(path).parts
    return "archive" in parts or str(path).startswith("archive-")


def filter_media_paths(paths: list, entities: StoryEntities, *, script: str = "") -> list:
    return filter_story_visuals(paths, entities, script=script)


def rank_media_paths(paths: list, entities: StoryEntities, *, script: str = "") -> list:
    """Filter to script-relevant files and sort best match first (videos preferred)."""

    scored: list[tuple[float, Path]] = []
    for path in paths:
        p = Path(path)
        if _is_rejected_path(p) or not is_story_visual(p, entities, script=script):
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


def partition_story_media(
    paths: list[Path],
    entities: StoryEntities,
    *,
    script: str = "",
) -> tuple[list[Path], list[Path]]:
    """Split strict subject visuals from disallowed filler."""

    subject: list[Path] = []
    broll: list[Path] = []
    for path in paths:
        if not is_story_visual(path, entities, script=script):
            continue
        if _is_stadium_broll(path):
            broll.append(path)
        else:
            subject.append(path)
    return subject, broll
