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

from typing import Any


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


def copyright_risk(post: dict[str, Any]) -> str:
    return str(review_field(post, "copyright_risk", "") or "").strip().lower()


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
