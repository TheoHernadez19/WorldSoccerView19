"""Fetch event-specific editorial images and videos from Getty Images.

Requires a Getty Images API subscription with download rights. Set in .env:

    GETTY_API_KEY=...
    GETTY_API_SECRET=...

Get credentials at https://developers.gettyimages.com (contact Getty sales if
you do not have API access yet). Editorial search is used for real player/team
/event footage (Messi, Argentina, World Cup, etc.).

IMPORTANT: You must have a valid Getty license for every asset downloaded.
Publishing without license coverage is a copyright violation.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from story_media import StoryEntities

TOKEN_URL = "https://authentication.gettyimages.com/oauth2/token"
API_ROOT = "https://api.gettyimages.com/v3"
MIN_BYTES = 12_000

_token_cache: dict[str, Any] = {"access_token": "", "expires_at": 0.0}


def have_getty_credentials() -> bool:
    return bool(os.getenv("GETTY_API_KEY", "").strip() and os.getenv("GETTY_API_SECRET", "").strip())


def fetch_story_media(
    entities: StoryEntities,
    event_queries: list[str],
    out_dir: str | Path = "assets",
    *,
    max_videos: int = 4,
    max_images: int = 6,
) -> list[Path]:
    """Search Getty editorial catalog and download event-relevant clips/photos."""

    if not have_getty_credentials():
        return []

    token = _access_token()
    if not token:
        return []

    api_key = os.getenv("GETTY_API_KEY", "").strip()
    clips_dir = Path(out_dir) / "clips"
    images_dir = Path(out_dir) / "images"
    clips_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    results: list[Path] = []

    for query in event_queries:
        if len([p for p in results if p.suffix == ".mp4"]) >= max_videos:
            break
        for item in _search_editorial_videos(api_key, token, query, page_size=8):
            if not _relevant(item, entities, query):
                continue
            path = _download_video(api_key, token, item, query, clips_dir)
            if path and path not in results:
                results.append(path)
            if len([p for p in results if p.suffix == ".mp4"]) >= max_videos:
                break

    for query in event_queries:
        if len([p for p in results if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]) >= max_images:
            break
        for item in _search_editorial_images(api_key, token, query, page_size=8):
            if not _relevant(item, entities, query):
                continue
            path = _download_image(api_key, token, item, query, images_dir)
            if path and path not in results:
                results.append(path)
            if len([p for p in results if p.suffix.lower() in {".jpg", ".jpeg", ".png"}]) >= max_images:
                break

    return results


def _access_token() -> str | None:
    now = time.time()
    if _token_cache["access_token"] and now < float(_token_cache["expires_at"]) - 60:
        return str(_token_cache["access_token"])

    import requests

    api_key = os.getenv("GETTY_API_KEY", "").strip()
    secret = os.getenv("GETTY_API_SECRET", "").strip()
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": api_key,
                "client_secret": secret,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=30,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
    except Exception:  # noqa: BLE001
        return None

    token = str(payload.get("access_token", "")).strip()
    if not token:
        return None
    expires_in = int(payload.get("expires_in") or 1800)
    _token_cache["access_token"] = token
    _token_cache["expires_at"] = now + expires_in
    return token


def _headers(api_key: str, token: str) -> dict[str, str]:
    return {
        "Api-Key": api_key,
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }


def _search_editorial_images(api_key: str, token: str, phrase: str, page_size: int = 8) -> list[dict]:
    import requests

    try:
        resp = requests.get(
            f"{API_ROOT}/search/images/editorial",
            headers=_headers(api_key, token),
            params={
                "phrase": phrase,
                "page_size": page_size,
                "sort_order": "best_match",
                "fields": "largest_downloads,title,caption,referral_destinations",
                "orientations": "vertical",
            },
            timeout=30,
        )
        if resp.status_code != 200:
            return []
        return list(resp.json().get("images") or [])
    except Exception:  # noqa: BLE001
        return []


def _search_editorial_videos(api_key: str, token: str, phrase: str, page_size: int = 8) -> list[dict]:
    import requests

    try:
        resp = requests.get(
            f"{API_ROOT}/search/videos/editorial",
            headers=_headers(api_key, token),
            params={
                "phrase": phrase,
                "page_size": page_size,
                "sort_order": "best_match",
                "fields": "largest_downloads,title,caption,referral_destinations",
            },
            timeout=30,
        )
        if resp.status_code != 200:
            return []
        return list(resp.json().get("videos") or [])
    except Exception:  # noqa: BLE001
        return []


def _relevant(item: dict, entities: StoryEntities, query: str = "") -> bool:
    import story_media

    text = " ".join(str(item.get(key, "")) for key in ("title", "caption", "id"))
    return story_media.is_relevant_media(
        text, entities, query, min_score=0.5 if story_media.is_cutaway_query(query, entities) else 0.75
    )


def _download_uri(api_key: str, token: str, item: dict) -> str | None:
    downloads = item.get("largest_downloads") or []
    for block in downloads:
        for link in block.get("downloads") or []:
            uri = str(link.get("uri", "")).strip()
            if uri:
                return uri
    asset_id = str(item.get("id", "")).strip()
    if not asset_id:
        return None
    # Fallback: construct standard download endpoint.
    kind = "videos" if "clip_length" in item or "aspect_ratio" in str(item) else "images"
    return f"{API_ROOT}/downloads/{kind}/{asset_id}"


def _download_image(api_key: str, token: str, item: dict, query: str, out_dir: Path) -> Path | None:
    asset_id = str(item.get("id", "")).strip()
    if not asset_id:
        return None
    dest = out_dir / f"getty-image-{_slug(query)}-{asset_id}.jpg"
    if dest.exists() and dest.stat().st_size > MIN_BYTES:
        return dest
    url = _download_uri(api_key, token, item) or f"{API_ROOT}/downloads/images/{asset_id}"
    file_url = _request_download_url(api_key, token, url)
    return dest if file_url and _save_url(file_url, dest) else None


def _download_video(api_key: str, token: str, item: dict, query: str, out_dir: Path) -> Path | None:
    asset_id = str(item.get("id", "")).strip()
    if not asset_id:
        return None
    dest = out_dir / f"getty-video-{_slug(query)}-{asset_id}.mp4"
    if dest.exists() and dest.stat().st_size > MIN_BYTES:
        return dest
    url = _download_uri(api_key, token, item) or f"{API_ROOT}/downloads/videos/{asset_id}"
    file_url = _request_download_url(api_key, token, url)
    return dest if file_url and _save_url(file_url, dest) else None


def _request_download_url(api_key: str, token: str, download_endpoint: str) -> str | None:
    import requests

    try:
        resp = requests.post(
            download_endpoint,
            headers=_headers(api_key, token),
            params={"auto_download": "false"},
            json={},
            timeout=60,
        )
        if resp.status_code == 200:
            payload = resp.json()
            for key in ("uri", "download_url", "url"):
                value = payload.get(key)
                if value:
                    return str(value)
            # Some responses nest the URI.
            for block in payload.get("downloads") or []:
                if block.get("uri"):
                    return str(block["uri"])
        if resp.status_code in {301, 302, 303}:
            return resp.headers.get("Location")
    except Exception:  # noqa: BLE001
        return None
    return None


def _save_url(url: str, dest: Path) -> bool:
    import requests

    try:
        with requests.get(url, stream=True, timeout=180, headers={"User-Agent": "WorldSoccerView/1.0"}) as resp:
            if resp.status_code != 200:
                return False
            with dest.open("wb") as handle:
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    handle.write(chunk)
        return dest.exists() and dest.stat().st_size > MIN_BYTES
    except Exception:  # noqa: BLE001
        if dest.exists():
            dest.unlink(missing_ok=True)
        return False


def _slug(text: str, max_len: int = 28) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    short = cleaned[:max_len] or "event"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]
    return f"{short}-{digest}"
