"""Fetch royalty-free b-roll and photos from Pexels for video backgrounds.

Pexels content is free to use under the Pexels License (no attribution required,
no copyright strikes), which keeps generated videos copyright-safe. Requires a
free API key in ``PEXELS_API_KEY``. All functions are best-effort: on a missing
key, network error, or no results they return an empty list rather than raising.

Downloads are cached under ``assets/clips`` (videos) and ``assets/images``
(photos) and reused on later runs.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

PEXELS_VIDEO_SEARCH = "https://api.pexels.com/videos/search"
PEXELS_PHOTO_SEARCH = "https://api.pexels.com/v1/search"
TARGET_W, TARGET_H = 1080, 1920
_SOCCER_QUERY_MARKERS = ("soccer", "football", "fifa", "goalkeeper", "national team", "world cup")


def _ensure_soccer_query(query: str) -> str:
    lowered = query.lower()
    if any(marker in lowered for marker in _SOCCER_QUERY_MARKERS):
        return query
    return f"{query} soccer football"


def have_pexels_key() -> bool:
    return bool(os.getenv("PEXELS_API_KEY", "").strip())


def fetch_broll(
    queries: list[str],
    out_dir: str | Path = "assets",
    max_videos: int = 4,
    max_photos: int = 3,
    videos_per_query: int = 2,
) -> list[Path]:
    """Fetch portrait videos and photos for the given search queries.

    Returns local file paths (videos first, then photos). Best-effort.
    """

    key = os.getenv("PEXELS_API_KEY", "").strip()
    if not key:
        return []

    assets = Path(out_dir)
    clips_dir = assets / "clips"
    images_dir = assets / "images"
    clips_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    results: list[Path] = []
    seen_queries = [q for q in dict.fromkeys(q.strip() for q in queries if q.strip())]
    seen_queries = [_ensure_soccer_query(q) for q in seen_queries]

    for query in seen_queries:
        if len([p for p in results if p.suffix == ".mp4"]) >= max_videos:
            break
        fetched = _fetch_videos(key, query, clips_dir, limit=videos_per_query)
        for path in fetched:
            if path not in results:
                results.append(path)

    for query in seen_queries:
        if len([p for p in results if p.suffix in {".jpg", ".jpeg"}]) >= max_photos:
            break
        path = _fetch_one_photo(key, query, images_dir)
        if path and path not in results:
            results.append(path)

    return results


def _fetch_videos(key: str, query: str, out_dir: Path, limit: int = 1) -> list[Path]:
    import requests

    found: list[Path] = []
    try:
        resp = requests.get(
            PEXELS_VIDEO_SEARCH,
            headers={"Authorization": key},
            params={"query": query, "orientation": "portrait", "per_page": 15, "size": "medium"},
            timeout=30,
        )
        if resp.status_code != 200:
            return found
        videos = resp.json().get("videos", [])
    except Exception:  # noqa: BLE001 - best-effort.
        return found

    for video in videos:
        if len(found) >= limit:
            break
        files = sorted(
            (f for f in video.get("video_files", []) if f.get("file_type") == "video/mp4"),
            key=lambda f: abs((f.get("height") or 0) - TARGET_H),
        )
        for f in files:
            height = f.get("height") or 0
            width = f.get("width") or 0
            if height >= width and height >= 720:
                link = f.get("link")
                if link:
                    dest = out_dir / f"pexels-{_slug(query)}-{video.get('id')}.mp4"
                    if dest.exists() or _download(link, dest):
                        found.append(dest)
                        break
    return found


def _fetch_one_video(key: str, query: str, out_dir: Path) -> Path | None:
    videos = _fetch_videos(key, query, out_dir, limit=1)
    return videos[0] if videos else None


def _fetch_one_photo(key: str, query: str, out_dir: Path) -> Path | None:
    import requests

    try:
        resp = requests.get(
            PEXELS_PHOTO_SEARCH,
            headers={"Authorization": key},
            params={"query": query, "orientation": "portrait", "per_page": 5},
            timeout=30,
        )
        if resp.status_code != 200:
            return None
        photos = resp.json().get("photos", [])
    except Exception:  # noqa: BLE001 - best-effort.
        return None

    for photo in photos:
        src = (photo.get("src") or {}).get("portrait") or (photo.get("src") or {}).get("large2x")
        if src:
            dest = out_dir / f"pexels-{_slug(query)}-{photo.get('id')}.jpg"
            if dest.exists() or _download(src, dest):
                return dest
    return None


def _download(url: str, dest: Path) -> bool:
    import requests

    try:
        with requests.get(url, stream=True, timeout=120) as resp:
            if resp.status_code != 200:
                return False
            with dest.open("wb") as handle:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    handle.write(chunk)
        return dest.exists() and dest.stat().st_size > 1024
    except Exception:  # noqa: BLE001 - best-effort.
        if dest.exists():
            dest.unlink(missing_ok=True)
        return False


def _slug(text: str) -> str:
    cleaned = "".join(c if c.isalnum() else "-" for c in text.lower()).strip("-")
    short = cleaned[:40] or "broll"
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    return f"{short}-{digest}"
