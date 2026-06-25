"""Buffer publishing client for approved World Soccer View posts.

Targets Buffer's GraphQL API (https://api.buffer.com). Buffer's classic REST
API (api.bufferapp.com/1) is deprecated and no longer issues working tokens, so
this client authenticates with a personal API key via the Authorization header
and uses GraphQL queries/mutations.

Key migration notes vs. the legacy REST API:
- "Profiles" are now "channels", scoped to an organization.
- "Updates" are now "posts", created one channel at a time via createPost.
- Media must be a publicly reachable URL; local file uploads are not supported.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

import approval as ap

DEFAULT_API_BASE_URL = "https://api.buffer.com"
RATE_LIMIT_STATE_PATH = Path("data") / "buffer-rate-limit.json"
_CHANNEL_CACHE_TTL_SEC = 3600


class BufferError(RuntimeError):
    """Raised when Buffer publishing fails."""


class BufferRateLimitError(BufferError):
    """Raised when Buffer returns 429; includes seconds until retry is allowed."""

    def __init__(self, message: str, *, retry_after_sec: float = 0) -> None:
        super().__init__(message)
        self.retry_after_sec = max(0.0, float(retry_after_sec or 0))


def buffer_rate_limited_until() -> float:
    """Unix timestamp when Buffer publish attempts may resume (0 = not limited)."""

    if not RATE_LIMIT_STATE_PATH.exists():
        return 0.0
    try:
        payload = json.loads(RATE_LIMIT_STATE_PATH.read_text(encoding="utf-8"))
        return float(payload.get("until", 0) or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def record_buffer_rate_limit(retry_after_sec: float, *, reason: str = "") -> float:
    """Persist a Buffer cooldown and return the ``until`` timestamp."""

    retry_after_sec = max(float(retry_after_sec or 0), 300.0)
    until = time.time() + retry_after_sec
    RATE_LIMIT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    RATE_LIMIT_STATE_PATH.write_text(
        json.dumps(
            {
                "until": until,
                "retry_after_sec": retry_after_sec,
                "reason": reason,
                "recorded_at": time.time(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return until


def clear_buffer_rate_limit() -> None:
    if RATE_LIMIT_STATE_PATH.exists():
        RATE_LIMIT_STATE_PATH.unlink(missing_ok=True)


@dataclass
class BufferPostResult:
    """Result from a Buffer post attempt."""

    post_id: str
    event_title: str
    status: str
    response: dict[str, Any] | None = None
    error: str = ""


class BufferClient:
    """Small Buffer GraphQL API wrapper.

    Supports listing channels and creating text or video posts. For video posts,
    provide a publicly reachable ``video_url`` (the GraphQL API does not accept
    local file uploads).
    """

    def __init__(
        self,
        access_token: str | None = None,
        base_url: str | None = None,
        organization_id: str | None = None,
        timeout_seconds: int = 90,
    ) -> None:
        self.access_token = access_token or os.getenv("BUFFER_ACCESS_TOKEN")
        self.base_url = (base_url or os.getenv("BUFFER_API_BASE_URL") or DEFAULT_API_BASE_URL).rstrip("/")
        self._organization_id = organization_id or os.getenv("BUFFER_ORGANIZATION_ID") or ""
        self.timeout_seconds = timeout_seconds
        self._channels_cache: tuple[float, dict[str, str]] | None = None
        if not self.access_token:
            raise BufferError("BUFFER_ACCESS_TOKEN is required to publish through Buffer")

    def _graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a GraphQL request and return the ``data`` object."""

        until = buffer_rate_limited_until()
        if until > time.time():
            remaining = until - time.time()
            raise BufferRateLimitError(
                f"Buffer rate limit active; retry in {int(remaining // 60)} min",
                retry_after_sec=remaining,
            )

        response = requests.post(
            self.base_url,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.access_token}",
            },
            json={"query": query, "variables": variables or {}},
            timeout=self.timeout_seconds,
        )
        if response.status_code == 401:
            raise BufferError(
                "Buffer authentication failed. Regenerate your API key at "
                "publish.buffer.com/settings/api and update .env."
            )
        if response.status_code == 429:
            retry_after = _parse_retry_after(response)
            record_buffer_rate_limit(
                retry_after,
                reason="429 Too Many Requests from Buffer GraphQL API",
            )
            raise BufferRateLimitError(
                "Buffer rate limit exceeded (429). Too many requests in the 24h window.",
                retry_after_sec=retry_after,
            )
        response.raise_for_status()
        payload = response.json()
        errors = payload.get("errors")
        if errors:
            messages = "; ".join(str(error.get("message", error)) for error in errors)
            raise BufferError(f"Buffer GraphQL error: {messages}")
        data = payload.get("data")
        if data is None:
            raise BufferError(f"Unexpected Buffer response: {payload}")
        return data

    def organization_id(self) -> str:
        """Return the configured organization id, or the account's first one."""

        if self._organization_id:
            return self._organization_id

        data = self._graphql(
            """
            query {
              account {
                organizations {
                  id
                  name
                }
              }
            }
            """
        )
        organizations = (data.get("account") or {}).get("organizations") or []
        if not organizations:
            raise BufferError("No Buffer organizations found for this API key")
        self._organization_id = str(organizations[0].get("id", ""))
        if not self._organization_id:
            raise BufferError("Buffer organization is missing an id")
        return self._organization_id

    def channels(self) -> list[dict[str, Any]]:
        """Return connected Buffer channels (formerly profiles)."""

        data = self._graphql(
            """
            query Channels($input: ChannelsInput!) {
              channels(input: $input) {
                id
                name
                service
                avatar
                isQueuePaused
              }
            }
            """,
            {"input": {"organizationId": self.organization_id()}},
        )
        channels = data.get("channels")
        if not isinstance(channels, list):
            raise BufferError(f"Unexpected Buffer channels response: {data}")
        return channels

    def create_post(
        self,
        text: str,
        channel_id: str,
        video_url: str = "",
        video_path: str = "",
        thumbnail_url: str = "",
        scheduled_at: str = "",
        service: str = "",
        title: str = "",
        youtube_category_id: str = "",
        youtube_privacy: str = "",
    ) -> dict[str, Any]:
        """Create a Buffer post for a single channel.

        For YouTube channels, Buffer requires a video title and a category, so
        pass ``service='youtube'`` with ``title`` and ``youtube_category_id``.
        """

        if not channel_id:
            raise BufferError("A Buffer channel_id is required")
        if not text.strip():
            raise BufferError("Post text cannot be empty")
        if video_path and not video_url:
            raise BufferError(
                "Buffer's GraphQL API requires a public video_url; local video_path uploads "
                "are not supported. Host the file and set video_url instead."
            )

        assets: list[dict[str, Any]] = []
        if video_url:
            video_asset: dict[str, Any] = {"url": video_url}
            if thumbnail_url:
                video_asset["thumbnailUrl"] = thumbnail_url
            assets.append({"video": video_asset})

        post_input: dict[str, Any] = {
            "channelId": channel_id,
            "text": text,
            "schedulingType": "automatic",
            "assets": assets,
        }
        if scheduled_at:
            post_input["mode"] = "customScheduled"
            post_input["dueAt"] = scheduled_at
        else:
            post_input["mode"] = "shareNow"

        if service.lower() == "youtube":
            youtube_meta: dict[str, Any] = {
                "title": (title or text).strip()[:100],
                "categoryId": youtube_category_id or "17",
                "privacy": youtube_privacy or "public",
            }
            post_input["metadata"] = {"youtube": youtube_meta}

        data = self._graphql(
            """
            mutation CreatePost($input: CreatePostInput!) {
              createPost(input: $input) {
                ... on PostActionSuccess {
                  post {
                    id
                    text
                    status
                    dueAt
                  }
                }
                ... on MutationError {
                  message
                }
              }
            }
            """,
            {"input": post_input},
        )
        result = data.get("createPost") or {}
        if "post" in result and result["post"]:
            return result
        message = result.get("message") or f"Unexpected createPost response: {result}"
        raise BufferError(message)


def publish_approved_posts(
    approval_file: str | Path,
    dry_run: bool = False,
    default_profile_ids: list[str] | None = None,
) -> list[BufferPostResult]:
    """Publish all posts with approved=true from an approval template."""

    path = Path(approval_file)
    if not path.exists():
        raise BufferError(f"Approval file does not exist: {approval_file}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if not isinstance(posts, list):
        raise BufferError("Approval file must contain a posts array")

    default_profile_ids = default_profile_ids or _profile_ids_from_env()
    approved_posts = [post for post in posts if bool(post.get("approved"))]
    results: list[BufferPostResult] = []

    if dry_run:
        return [_dry_run_result(post, default_profile_ids) for post in approved_posts]

    client = BufferClient()
    service_by_channel = _channel_service_map(client)
    posted_any = False
    for post in approved_posts:
        if post.get("published"):
            results.append(
                BufferPostResult(str(post.get("id", "")), str(post.get("event_title", "")),
                                 "skipped", error="already published")
            )
            continue
        post_results = _publish_one_post(client, post, default_profile_ids, service_by_channel)
        results.extend(post_results)
        if any(r.status == "posted" for r in post_results):
            _mark_published(post)
            posted_any = True
    if posted_any:
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return results


def publish_post(
    approval_file: str | Path,
    post_id: str,
    dry_run: bool = False,
    default_profile_ids: list[str] | None = None,
    force: bool = False,
) -> list[BufferPostResult]:
    """Publish a single post (by id) - used by the dashboard's per-short button.

    Skips posts already marked ``published`` (unless ``force``) and records the
    ``published`` flag back into the approval file to prevent duplicate posts.
    """

    path = Path(approval_file)
    if not path.exists():
        raise BufferError(f"Approval file does not exist: {approval_file}")
    payload = json.loads(path.read_text(encoding="utf-8"))
    post = next((p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id), None)
    if post is None:
        raise BufferError(f"Post id not found: {post_id}")

    default_profile_ids = default_profile_ids or _profile_ids_from_env()
    if dry_run:
        return [_dry_run_result(post, default_profile_ids)]

    if post.get("published") and not force:
        return [
            BufferPostResult(str(post.get("id", "")), str(post.get("event_title", "")),
                             "skipped", error="already published (use force to repost)")
        ]

    client = BufferClient()
    try:
        service_by_channel = _channel_service_map(client)
        results = _publish_one_post(client, post, default_profile_ids, service_by_channel)
    except BufferRateLimitError as exc:
        return [
            BufferPostResult(
                str(post.get("id", "")),
                str(post.get("event_title", "")),
                "rate_limited",
                error=str(exc),
            )
        ]
    if any(r.status == "posted" for r in results):
        _mark_published(post)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        clear_buffer_rate_limit()
    return results


def _mark_published(post: dict[str, Any]) -> None:
    from datetime import datetime, timezone

    post["published"] = True
    post["published_at"] = datetime.now(timezone.utc).isoformat()


def _dry_run_result(post: dict[str, Any], default_profile_ids: list[str]) -> BufferPostResult:
    video_url = ap.get_video_url(post)
    if video_url:
        note = "ready to publish"
    elif ap.get_video_path(post):
        note = (
            "NOT publishable yet: Buffer needs a public video_url. "
            "Upload the generated local video to a public URL and set video_url."
        )
    else:
        note = "NOT publishable yet: no video_url or video_path."
    return BufferPostResult(
        post_id=str(post.get("id", "")),
        event_title=str(post.get("event_title", "")),
        status="dry_run",
        response={
            "text": ap.post_text(post),
            "channel_ids": post.get("profile_ids") or default_profile_ids,
            "video_url": video_url,
            "video_path": ap.get_video_path(post),
            "thumbnail_url": ap.public_field(post, "thumbnail_url", ""),
            "scheduled_at": ap.public_field(post, "scheduled_at", ""),
            "note": note,
        },
    )


def _publish_one_post(
    client: "BufferClient",
    post: dict[str, Any],
    default_profile_ids: list[str],
    service_by_channel: dict[str, str],
) -> list[BufferPostResult]:
    post_id = str(post.get("id", ""))
    event_title = str(post.get("event_title", ""))
    channel_ids = list(post.get("profile_ids") or default_profile_ids)
    video_url = ap.get_video_url(post)
    title = str(ap.public_field(post, "title", "") or post.get("event_title") or "").strip()
    youtube_category_id = os.getenv("BUFFER_YOUTUBE_CATEGORY_ID", "17")
    youtube_privacy = os.getenv("BUFFER_YOUTUBE_PRIVACY", "public")

    if not channel_ids:
        return [BufferPostResult(post_id, event_title, "failed",
                                 error="No channel ids (set profile_ids or BUFFER_PROFILE_IDS)")]
    if not video_url:
        return [BufferPostResult(post_id, event_title, "skipped",
                                 error="Buffer needs a public video_url. Run upload first.")]

    results: list[BufferPostResult] = []
    for channel_id in channel_ids:
        try:
            response = client.create_post(
                text=ap.post_text(post),
                channel_id=str(channel_id),
                video_url=video_url,
                thumbnail_url=str(ap.public_field(post, "thumbnail_url", "")),
                scheduled_at=str(ap.public_field(post, "scheduled_at", "")),
                service=service_by_channel.get(str(channel_id), ""),
                title=title,
                youtube_category_id=youtube_category_id,
                youtube_privacy=youtube_privacy,
            )
            results.append(BufferPostResult(f"{post_id}@{channel_id}", event_title, "posted", response=response))
        except Exception as exc:  # noqa: BLE001 - preserve per-post results.
            results.append(BufferPostResult(f"{post_id}@{channel_id}", event_title, "failed", error=str(exc)))
    return results


def _channel_service_map(client: "BufferClient") -> dict[str, str]:
    """Map channel id -> service (e.g. youtube). Cached to reduce API calls."""

    now = time.time()
    cached = client._channels_cache
    if cached and (now - cached[0]) < _CHANNEL_CACHE_TTL_SEC:
        return cached[1]

    try:
        channels = client.channels()
    except BufferRateLimitError:
        raise
    except Exception:  # noqa: BLE001 - metadata enrichment is best-effort.
        return {}
    mapping: dict[str, str] = {}
    for channel in channels:
        channel_id = str(channel.get("id", ""))
        if channel_id:
            mapping[channel_id] = str(channel.get("service", "")).lower()
    client._channels_cache = (now, mapping)
    return mapping


def _parse_retry_after(response: requests.Response) -> float:
    header = response.headers.get("Retry-After", "")
    try:
        if header:
            return float(header)
    except ValueError:
        pass
    try:
        payload = response.json()
        for error in payload.get("errors") or []:
            extensions = error.get("extensions") or {}
            if extensions.get("code") == "RATE_LIMIT_EXCEEDED":
                # Buffer's 24h window — default to 6h if header missing.
                return 6 * 3600
    except Exception:  # noqa: BLE001
        pass
    return 3600.0


def _profile_ids_from_env() -> list[str]:
    raw = os.getenv("BUFFER_PROFILE_IDS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]
