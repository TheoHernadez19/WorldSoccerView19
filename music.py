"""Automatic football-edit music selection for World Soccer View.

Picks background music by story type from category folders under ``assets/music``.
You add the tracks (royalty-free / football-edit style: Brazilian phonk, dark
phonk, trap edits, emotional trap, etc.). This module NEVER downloads music and
never uses copyrighted songs - it only selects from files you provide.

Mix target: voice 100%, music ~15-18% so the Adam voiceover stays clear.
"""

from __future__ import annotations

import os
import random
from pathlib import Path
from typing import Any

SUPPORTED_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg")

# Selection order matters: the first category whose keywords match wins.
CATEGORIES = ["world_cup", "shock_upset", "underdog", "transfer", "player_story", "general"]

CATEGORY_KEYWORDS: dict[str, list[str]] = {
    "world_cup": ["world cup", "club world cup", "international", "fifa"],
    "shock_upset": ["shock", "upset", "stunned", "stuns", "stun", "giant killer", "giant-killer", "controversy"],
    "underdog": ["underdog", "small nation", "historic", "history", "miracle", "first ever", "first world cup"],
    "transfer": ["transfer", "fabrizio", "here we go", "signing", "medical", "deal agreed"],
    "player_story": [
        "messi", "ronaldo", "mbappe", "yamal", "bellingham", "comeback", "injury",
        "injured", "legacy", "haaland", "neymar", "vinicius",
    ],
}

# Per-category visual pacing (seconds per beat): (target, max). Faster for hype.
CATEGORY_PACING: dict[str, tuple[float, float]] = {
    "world_cup": (1.7, 2.0),
    "shock_upset": (1.2, 1.5),
    "underdog": (2.4, 3.0),
    "transfer": (1.7, 2.0),
    "player_story": (2.4, 3.0),
    "general": (1.7, 2.0),
}


def music_volume() -> float:
    """Background music volume (voice stays at 100%). From MUSIC_VOLUME, default 0.18."""

    raw = os.getenv("MUSIC_VOLUME", "").strip()
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return 0.18


def detect_category(story: Any) -> str:
    """Pick the best music category from a story's tags/title/hook/script."""

    text = _story_text(story)
    for category in CATEGORIES:
        if category == "general":
            continue
        if any(keyword in text for keyword in CATEGORY_KEYWORDS.get(category, [])):
            return category
    return "general"


def beat_pacing(category: str) -> tuple[float, float]:
    return CATEGORY_PACING.get(category, CATEGORY_PACING["general"])


def select_music_for_story(story: Any, assets_dir: str | Path = "assets") -> Path | None:
    """Choose a random track for the story's category.

    Falls back to ``general`` if the category folder is empty, then to no music
    (with a clear warning). Logs which category/file was selected.
    """

    music_root = Path(assets_dir) / "music"
    category = detect_category(story)

    chosen = _random_track(music_root / category)
    if chosen:
        print(f"Music: category '{category}' -> {chosen.name}")
        return chosen

    if category != "general":
        fallback = _random_track(music_root / "general")
        if fallback:
            print(f"Music: '{category}' empty, using general -> {fallback.name}")
            return fallback

    try:
        import music_fetcher

        fetched = music_fetcher.fetch_default_track(assets_dir, category)
        if fetched:
            print(f"Music: downloaded -> {fetched.name}")
            return fetched
    except Exception:  # noqa: BLE001
        pass

    print(f"No music found. Add tracks to assets/music/{category}/.")
    return None


def folder_status(assets_dir: str | Path = "assets") -> dict[str, int]:
    """Return track counts per category folder."""

    music_root = Path(assets_dir) / "music"
    return {category: len(_tracks(music_root / category)) for category in CATEGORIES}


def _random_track(folder: Path) -> Path | None:
    tracks = _tracks(folder)
    return random.choice(tracks) if tracks else None


def _tracks(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in SUPPORTED_EXTS)


def _story_text(story: Any) -> str:
    if isinstance(story, str):
        return story.lower()
    if isinstance(story, dict):
        parts = [str(story.get(k, "")) for k in ("hook", "title", "script", "event_title")]
        tags = story.get("hashtags") or story.get("tags") or []
        parts.append(" ".join(str(t) for t in tags) if isinstance(tags, (list, tuple)) else str(tags))
        return " ".join(parts).lower()
    parts = [str(getattr(story, attr, "") or "") for attr in ("hook", "title", "script", "event_title")]
    tags = getattr(story, "hashtags", None) or getattr(story, "tags", None) or []
    parts.append(" ".join(str(t) for t in tags) if isinstance(tags, (list, tuple)) else str(tags))
    return " ".join(parts).lower()
