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
    "collection:netlabels AND mediatype:audio AND (instrumental OR electronic)",
)
_SKIP_TITLE = ("fm ", "radio", "podcast", "talk", "news", "interview", "sermon", "speech", "audiobook")
_STYLE_HINTS = ("phonk", "trap", "electronic", "cinematic", "ambient", "beat", "drill", "edit")


def fetch_default_track(out_dir: str | Path, category: str = "world_cup") -> Path | None:
    """Download one background track into ``assets/music/<category>/`` if missing."""

    tracks = fetch_tracks_for_category(out_dir, category, want=1)
    return tracks[0] if tracks else None


def fetch_tracks_for_category(out_dir: str | Path, category: str, *, want: int = 3) -> list[Path]:
    """Download up to ``want`` distinct loop-friendly tracks for a category."""

    folder = Path(out_dir) / "music" / category
    folder.mkdir(parents=True, exist_ok=True)
    existing = sorted(
        p for p in folder.iterdir() if p.suffix.lower() in {".mp3", ".m4a", ".wav", ".aac", ".ogg"}
    )
    if len(existing) >= want:
        return existing[:want]

    import requests

    fetched: list[Path] = []
    seen_ids: set[str] = {p.stem for p in existing}

    for query in _CANDIDATE_QUERIES:
        if len(existing) + len(fetched) >= want:
            break
        try:
            resp = requests.get(
                SEARCH_URL,
                params={
                    "q": query,
                    "fl[]": ["identifier", "title"],
                    "rows": 12,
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

        ranked = sorted(
            docs,
            key=lambda doc: _style_score(str(doc.get("title", ""))),
            reverse=True,
        )
        for doc in ranked:
            if len(existing) + len(fetched) >= want:
                break
            identifier = str(doc.get("identifier", "")).strip()
            title = str(doc.get("title", "")).lower()
            if not identifier or identifier in seen_ids:
                continue
            if any(skip in title for skip in _SKIP_TITLE):
                continue
            path = _download_archive_audio(identifier, folder)
            if path:
                seen_ids.add(identifier)
                fetched.append(path)

    return [*existing, *fetched][:want]


def _style_score(title: str) -> int:
    lower = title.lower()
    return sum(2 for hint in _STYLE_HINTS if hint in lower)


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
