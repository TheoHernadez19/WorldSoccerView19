"""Best-effort royalty-free music download when local category folders are empty."""

from __future__ import annotations

import re
from pathlib import Path

SEARCH_URL = "https://archive.org/advancedsearch.php"
USER_AGENT = "WorldSoccerView/1.0 (local content bot; non-commercial)"

# Short, loop-friendly tracks on Internet Archive (royalty-free / CC).
_CANDIDATE_QUERIES = (
    "collection:royalty-free AND mediatype:audio AND (instrumental OR cinematic)",
    "collection:opensource_audio AND mediatype:audio AND (electronic OR ambient)",
)
_SKIP_TITLE = ("fm ", "radio", "podcast", "talk", "news", "interview", "sermon")


def fetch_default_track(out_dir: str | Path, category: str = "world_cup") -> Path | None:
    """Download one background track into ``assets/music/<category>/`` if missing."""

    folder = Path(out_dir) / "music" / category
    folder.mkdir(parents=True, exist_ok=True)
    existing = sorted(p for p in folder.iterdir() if p.suffix.lower() in {".mp3", ".m4a", ".wav", ".aac", ".ogg"})
    if existing:
        return existing[0]

    import requests

    for query in _CANDIDATE_QUERIES:
        try:
            resp = requests.get(
                SEARCH_URL,
                params={
                    "q": query,
                    "fl[]": ["identifier", "title"],
                    "rows": 5,
                    "output": "json",
                },
                headers={"User-Agent": USER_AGENT},
                timeout=30,
            )
            if resp.status_code != 200:
                continue
            docs = resp.json().get("response", {}).get("docs", [])
        except Exception:  # noqa: BLE001
            continue

        for doc in docs:
            identifier = str(doc.get("identifier", "")).strip()
            title = str(doc.get("title", "")).lower()
            if not identifier or any(skip in title for skip in _SKIP_TITLE):
                continue
            path = _download_archive_audio(identifier, folder)
            if path:
                return path
    return None


def _download_archive_audio(identifier: str, out_dir: Path) -> Path | None:
    import requests

    try:
        meta = requests.get(
            f"https://archive.org/metadata/{identifier}",
            headers={"User-Agent": USER_AGENT},
            timeout=30,
        ).json()
    except Exception:  # noqa: BLE001
        return None

    files = meta.get("files", [])
    audio_files = [
        f for f in files
        if str(f.get("format", "")).lower() in {"mp3", "vbr mp3", "ogg vorbis"}
        and int(f.get("size") or 0) < 12_000_000
    ]
    if not audio_files:
        return None

    chosen = audio_files[0]
    filename = chosen.get("name", "")
    if not filename:
        return None

    slug = re.sub(r"[^a-z0-9]+", "-", identifier.lower()).strip("-")[:40]
    dest = out_dir / f"archive-{slug}.mp3"
    if dest.exists() and dest.stat().st_size > 10_000:
        return dest

    url = f"https://archive.org/download/{identifier}/{filename}"
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=120, stream=True)
        if resp.status_code != 200:
            return None
        dest.write_bytes(resp.content)
    except Exception:  # noqa: BLE001
        return None

    return dest if dest.exists() and dest.stat().st_size > 10_000 else None
