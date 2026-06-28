"""Accessors for approval-file posts.

Posts use a two-section schema that separates private review data from public,
publishable content:

    {
      "review_metadata": {"opportunity_score", "copyright_risk", "source_links",
                          "posting_recommendation"},
      "public_content":  {"hook", "title", "script", "caption", "hashtags",
                          "video_url", "video_path", "thumbnail_url", "scheduled_at"},
      "approved": false
    }

These helpers read the new schema and transparently fall back to the older flat
schema so existing approval files keep working.
"""

from __future__ import annotations

import re
from typing import Any


def _parse_scoreline(text: str) -> tuple[str, str, str]:
    """Return (home_team, away_team, scoreline) when a result is mentioned."""

    blob = text or ""
    draw = re.search(
        r"([A-Z][A-Za-z\s'.]+?)\s+were\s+held(?:\s+to)?\s+a\s+(\d+)\s*[-–]\s*(\d+)\s+draw\s+by\s+([A-Z][A-Za-z\s'.]+?)(?:[\.\,]|$)",
        blob,
        flags=re.IGNORECASE,
    )
    if draw:
        home, s1, s2, away = draw.group(1).strip(), draw.group(2), draw.group(3), draw.group(4).strip()
        return home, away, f"{s1} - {s2}"

    held = re.search(
        r"held\s+(?:one of the pre-tournament favorites,\s*)?([A-Z][A-Za-z\s'.]+?),\s+to\s+a\s+(\d+)\s*[-–]\s*(\d+)\s+draw",
        blob,
        flags=re.IGNORECASE,
    )
    if held:
        away, s1, s2 = held.group(1).strip(), held.group(2), held.group(3)
        home_match = re.search(r"([A-Z][A-Za-z\s'.]+?)\s+produced", blob)
        home = home_match.group(1).strip() if home_match else ""
        return home, away, f"{s1} - {s2}"

    simple = re.search(r"\b(\d+)\s*[-–]\s*(\d+)\b", blob)
    if simple:
        return "", "", f"{simple.group(1)} - {simple.group(2)}"
    return "", "", ""


def post_to_video_spec(post: dict[str, Any]):
    """Build a VideoSpec from an approval post (public content + story entities)."""

    from story_media import extract_story_entities
    from video_generator import VideoSpec, _caption_pages

    hook = str(public_field(post, "hook", ""))
    title = str(public_field(post, "title", "") or post.get("event_title", ""))
    event_title = str(post.get("event_title", "") or title)
    script = str(public_field(post, "script", "") or public_field(post, "caption", ""))
    hashtags = list(public_field(post, "hashtags", []) or [])
    home_team = str(public_field(post, "home_team", ""))
    away_team = str(public_field(post, "away_team", ""))
    scoreline = str(public_field(post, "scoreline", ""))

    entities = extract_story_entities(
        title=title,
        event_title=event_title,
        hook=hook,
        script=script,
        hashtags=hashtags,
        home_team=home_team,
        away_team=away_team,
    )
    if not home_team and len(entities.teams) >= 2:
        home_team, away_team = entities.teams[0], entities.teams[1]
    elif not home_team and entities.teams:
        home_team = entities.teams[0]

    if not scoreline:
        parsed_home, parsed_away, parsed_score = _parse_scoreline(f"{title}. {script}")
        if parsed_score:
            scoreline = parsed_score
            if parsed_home and not home_team:
                home_team = parsed_home
            if parsed_away and not away_team:
                away_team = parsed_away

    stored_captions = public_field(post, "captions", []) or []
    captions = [str(c).strip() for c in stored_captions if str(c).strip()] if stored_captions else _caption_pages(script)

    return VideoSpec(
        hook=hook,
        title=title,
        event_title=event_title,
        script=script,
        captions=captions,
        home_team=home_team,
        away_team=away_team,
        scoreline=scoreline,
        hashtags=hashtags,
        post_id=str(post.get("id") or ""),
    )


def public_content(post: dict[str, Any]) -> dict[str, Any]:
    section = post.get("public_content")
    return section if isinstance(section, dict) else {}


def review_metadata(post: dict[str, Any]) -> dict[str, Any]:
    section = post.get("review_metadata")
    return section if isinstance(section, dict) else {}


def public_field(post: dict[str, Any], name: str, default: Any = "") -> Any:
    """Read a public field, preferring public_content, then legacy top-level."""

    section = public_content(post)
    if name in section and section[name] not in (None, "", []):
        return section[name]
    return post.get(name, default)


def review_field(post: dict[str, Any], name: str, default: Any = "") -> Any:
    section = review_metadata(post)
    if name in section and section[name] not in (None, ""):
        return section[name]
    # Legacy flat fields.
    legacy = {"opportunity_score": "score", "copyright_risk": "copyright_risk"}
    return post.get(legacy.get(name, name), default)


def get_video_url(post: dict[str, Any]) -> str:
    return str(public_field(post, "video_url", "")).strip()


def get_video_path(post: dict[str, Any]) -> str:
    return str(public_field(post, "video_path", "")).strip()


def set_video_url(post: dict[str, Any], url: str) -> None:
    if isinstance(post.get("public_content"), dict):
        post["public_content"]["video_url"] = url
    else:
        post["video_url"] = url


def set_video_path(post: dict[str, Any], path: str) -> None:
    if isinstance(post.get("public_content"), dict):
        post["public_content"]["video_path"] = path
    else:
        post["video_path"] = path


def score(post: dict[str, Any]) -> float:
    try:
        return float(review_field(post, "opportunity_score", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def story_fingerprint(post: dict[str, Any]) -> str:
    """Stable key for the same news story across scout batches."""

    import hashlib

    title = str(
        post.get("event_title") or public_field(post, "title", "") or ""
    ).strip().lower()
    title = re.sub(r"\s+", " ", title)
    links = review_field(post, "source_links", []) or []
    link = ""
    if links:
        link = str(links[0]).strip().lower().split("?")[0]
    raw = f"{title}|{link}" if link else title
    if not raw.strip("|"):
        return str(post.get("id", ""))
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def copyright_risk(post: dict[str, Any]) -> str:
    return str(review_field(post, "copyright_risk", "") or "").strip().lower()


def set_public_field(post: dict[str, Any], name: str, value: Any) -> None:
    """Write a public field into public_content (or legacy top-level)."""

    if isinstance(post.get("public_content"), dict):
        post["public_content"][name] = value
    else:
        post[name] = value


def post_text(post: dict[str, Any]) -> str:
    """Build Buffer post text from public caption + hashtags (or legacy text)."""

    text = str(public_field(post, "text", "")).strip()
    if text:
        return text
    caption = str(public_field(post, "caption", "")).strip()
    hashtags = public_field(post, "hashtags", []) or []
    if isinstance(hashtags, list):
        tag_line = " ".join(str(tag).strip() for tag in hashtags if str(tag).strip())
    else:
        tag_line = str(hashtags).strip()
    return "\n\n".join(part for part in (caption, tag_line) if part)
