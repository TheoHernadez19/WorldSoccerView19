"""Automatic football-edit music selection for World Soccer View.

Picks background music by story type from category folders under ``assets/music``.
You add the tracks (royalty-free / football-edit style: Brazilian phonk, dark
phonk, trap edits, emotional trap, etc.). This module NEVER downloads music and
never uses copyrighted songs - it only selects from files you provide.

Mix target: voice 100%, music ~15-18% so the Adam voiceover stays clear.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

SUPPORTED_EXTS = (".mp3", ".wav", ".m4a", ".aac", ".ogg")

# Selection order matters: the first category whose keywords match wins.
CATEGORIES = ["world_cup", "shock_upset", "underdog", "transfer", "player_story", "general"]

# Extra pools used when category folders are thin — tier folders hold alternates.
EXTRA_POOL_DIRS = ("tier1", "tier2", "tier3", "tier4")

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
    """Choose a story-specific track from category + shared pools.

    Uses a stable seed per story so each post gets a consistent but varied pick.
    When local folders are thin, downloads additional royalty-free tracks.
    """

    music_root = Path(assets_dir) / "music"
    category = detect_category(story)
    seed = _story_seed(story)

    pool = _build_track_pool(music_root, category)
    if len(pool) < 3:
        _ensure_music_library(Path(assets_dir), category, target_count=5)
        pool = _build_track_pool(music_root, category)
    chosen = _seeded_track(pool, seed)
    if chosen:
        print(f"Music: category '{category}' -> {chosen.name} (pool={len(pool)}, seed={seed})")
        return chosen

    print(f"No music found. Add tracks to assets/music/{category}/ or tier folders.")
    return None


def folder_status(assets_dir: str | Path = "assets") -> dict[str, int]:
    """Return track counts per category folder."""

    music_root = Path(assets_dir) / "music"
    status = {category: len(_tracks(music_root / category)) for category in CATEGORIES}
    for tier in EXTRA_POOL_DIRS:
        status[tier] = len(_tracks(music_root / tier))
    return status


def _build_track_pool(music_root: Path, category: str) -> list[Path]:
    """Category tracks first, then general + tier alternates (deduped)."""

    ordered_dirs = [music_root / category, music_root / "general", *(music_root / tier for tier in EXTRA_POOL_DIRS)]
    pool: list[Path] = []
    seen: set[str] = set()
    for folder in ordered_dirs:
        for track in _tracks(folder):
            key = str(track.resolve())
            if key in seen:
                continue
            seen.add(key)
            pool.append(track)
    return pool


def _ensure_music_library(assets_dir: Path, category: str, *, target_count: int) -> None:
    folder = assets_dir / "music" / category
    current = len(_tracks(folder))
    if current >= target_count:
        return
    try:
        import music_fetcher

        music_fetcher.fetch_tracks_for_category(
            assets_dir,
            category,
            want=max(1, target_count - current),
        )
    except Exception:  # noqa: BLE001
        pass


def _seeded_track(tracks: list[Path], seed: int) -> Path | None:
    if not tracks:
        return None
    ordered = sorted(tracks, key=lambda p: p.name.lower())
    return ordered[seed % len(ordered)]


def _tracks(folder: Path) -> list[Path]:
    if not folder.exists():
        return []
    return sorted(p for p in folder.iterdir() if p.suffix.lower() in SUPPORTED_EXTS)


def _story_seed(story: Any) -> int:
    from story_media import story_seed

    if isinstance(story, dict):
        return story_seed(
            str(story.get("post_id") or story.get("id") or ""),
            str(story.get("title") or story.get("event_title") or ""),
            str(story.get("hook") or ""),
        )
    return story_seed(
        str(getattr(story, "post_id", "") or ""),
        str(getattr(story, "title", "") or getattr(story, "event_title", "") or ""),
        str(getattr(story, "hook", "") or ""),
    )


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
