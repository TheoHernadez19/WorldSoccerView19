"""Buffer publishing client for approved World Soccer View posts."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests


class BufferError(RuntimeError):
    """Raised when Buffer publishing fails."""


@dataclass
class BufferPostResult:
    """Result from a Buffer post attempt."""

    post_id: str
    event_title: str
    status: str
    response: dict[str, Any] | None = None
    error: str = ""


class BufferClient:
    """Small Buffer API wrapper.

    The client supports text posts and video posts. For video posts, provide either
    a publicly reachable video_url or a local video_path in the approval JSON.
    """

    def __init__(
        self,
        access_token: str | None = None,
        base_url: str | None = None,
        timeout_seconds: int = 90,
    ) -> None:
        self.access_token = access_token or os.getenv("BUFFER_ACCESS_TOKEN")
        self.base_url = (base_url or os.getenv("BUFFER_API_BASE_URL") or "https://api.bufferapp.com/1").rstrip("/")
        self.timeout_seconds = timeout_seconds
        if not self.access_token:
            raise BufferError("BUFFER_ACCESS_TOKEN is required to publish through Buffer")

    def profiles(self) -> list[dict[str, Any]]:
        """Return connected Buffer profiles."""

        response = requests.get(
            f"{self.base_url}/profiles.json",
            params={"access_token": self.access_token},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list):
            raise BufferError(f"Unexpected Buffer profiles response: {data}")
        return data

    def create_update(
        self,
        text: str,
        profile_ids: list[str],
        video_url: str = "",
        video_path: str = "",
        thumbnail_path: str = "",
        scheduled_at: str = "",
    ) -> dict[str, Any]:
        """Create a Buffer update for one or more profiles."""

        if not profile_ids:
            raise BufferError("At least one Buffer profile_id is required")
        if not text.strip():
            raise BufferError("Post text cannot be empty")

        data: list[tuple[str, str]] = [
            ("access_token", self.access_token),
            ("text", text),
            ("shorten", "false"),
        ]
        for profile_id in profile_ids:
            data.append(("profile_ids[]", profile_id))

        if scheduled_at:
            data.append(("scheduled_at", scheduled_at))
        else:
            data.append(("now", "true"))

        files = {}
        handles = []
        try:
            if video_url:
                data.append(("media[video]", video_url))
            elif video_path:
                path = Path(video_path)
                if not path.exists():
                    raise BufferError(f"Video file does not exist: {video_path}")
                handle = path.open("rb")
                handles.append(handle)
                files["media[video]"] = (path.name, handle, "video/mp4")

            if thumbnail_path:
                thumb = Path(thumbnail_path)
                if not thumb.exists():
                    raise BufferError(f"Thumbnail file does not exist: {thumbnail_path}")
                handle = thumb.open("rb")
                handles.append(handle)
                files["media[thumbnail]"] = (thumb.name, handle, "image/jpeg")

            response = requests.post(
                f"{self.base_url}/updates/create.json",
                data=data,
                files=files or None,
                timeout=self.timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("success") is False:
                raise BufferError(str(payload))
            return payload
        finally:
            for handle in handles:
                handle.close()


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
        for post in approved_posts:
            results.append(
                BufferPostResult(
                    post_id=str(post.get("id", "")),
                    event_title=str(post.get("event_title", "")),
                    status="dry_run",
                    response={
                        "text": post.get("text", ""),
                        "profile_ids": post.get("profile_ids") or default_profile_ids,
                        "video_url": post.get("video_url", ""),
                        "video_path": post.get("video_path", ""),
                    },
                )
            )
        return results

    client = BufferClient()
    for post in approved_posts:
        post_id = str(post.get("id", ""))
        event_title = str(post.get("event_title", ""))
        try:
            response = client.create_update(
                text=str(post.get("text", "")),
                profile_ids=list(post.get("profile_ids") or default_profile_ids),
                video_url=str(post.get("video_url", "")),
                video_path=str(post.get("video_path", "")),
                thumbnail_path=str(post.get("thumbnail_path", "")),
                scheduled_at=str(post.get("scheduled_at", "")),
            )
            results.append(BufferPostResult(post_id, event_title, "posted", response=response))
        except Exception as exc:  # noqa: BLE001 - preserve per-post results.
            results.append(BufferPostResult(post_id, event_title, "failed", error=str(exc)))

    return results


def _profile_ids_from_env() -> list[str]:
    raw = os.getenv("BUFFER_PROFILE_IDS", "")
    return [item.strip() for item in raw.split(",") if item.strip()]
