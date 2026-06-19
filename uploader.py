"""Upload generated videos to a public URL via GitHub Releases.

Buffer requires a publicly reachable ``video_url``. This module uploads local
MP4s (from the approval file's ``video_path`` entries) as GitHub Release assets
and writes the resulting public download URLs back into the approval JSON.

Backends:
- ``gh`` CLI if installed and authenticated (preferred, handles auth for you).
- GitHub REST API using a token from ``GITHUB_TOKEN`` / ``GH_TOKEN`` otherwise.

Notes:
- The repository must be public for the asset URL to be reachable without auth.
- Dry-run prints the plan and never uploads or modifies the approval file.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import approval as ap

DEFAULT_TAG = "wsv-media"
API_ROOT = "https://api.github.com"
UPLOADS_ROOT = "https://uploads.github.com"


class UploadError(RuntimeError):
    """Raised when uploading to GitHub Releases fails."""


@dataclass
class UploadResult:
    post_id: str
    video_path: str
    status: str  # uploaded | skipped | failed | dry_run
    video_url: str = ""
    error: str = ""


def upload_videos(
    approval_file: str | Path,
    dry_run: bool = False,
    tag: str | None = None,
    repo: str | None = None,
    post_id: str | None = None,
) -> list[UploadResult]:
    """Upload local videos referenced by an approval file to GitHub Releases."""

    path = Path(approval_file)
    if not path.exists():
        raise UploadError(f"Approval file does not exist: {approval_file}")

    payload = json.loads(path.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if not isinstance(posts, list):
        raise UploadError("Approval file must contain a posts array")

    tag = tag or os.getenv("GITHUB_RELEASE_TAG") or DEFAULT_TAG
    repo = repo or _resolve_repo()

    pending = [post for post in posts if _needs_upload(post)]
    if post_id:
        pending = [post for post in pending if str(post.get("id", "")) == post_id]
    results: list[UploadResult] = []

    if dry_run:
        for post in pending:
            video_path = ap.get_video_path(post)
            results.append(
                UploadResult(
                    post_id=str(post.get("id", "")),
                    video_path=video_path,
                    status="dry_run",
                    video_url=_predict_asset_url(repo, tag, Path(video_path).name),
                )
            )
        return results

    if not pending:
        return results

    backend = _select_backend()
    _ensure_release(backend, repo, tag)

    changed = False
    for post in pending:
        post_id = str(post.get("id", ""))
        video_path = ap.get_video_path(post)
        try:
            url = _upload_asset(backend, repo, tag, Path(video_path))
            ap.set_video_url(post, url)
            changed = True
            results.append(UploadResult(post_id, video_path, "uploaded", video_url=url))
        except Exception as exc:  # noqa: BLE001 - keep per-file results.
            results.append(UploadResult(post_id, video_path, "failed", error=str(exc)))

    if changed:
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    return results


def _needs_upload(post: dict[str, Any]) -> bool:
    if ap.get_video_url(post):
        return False
    video_path = ap.get_video_path(post)
    return bool(video_path) and Path(video_path).exists()


# ---------------------------------------------------------------------------
# Backend selection
# ---------------------------------------------------------------------------


@dataclass
class _Backend:
    kind: str  # "gh" or "rest"
    token: str = ""


def _select_backend() -> _Backend:
    if shutil.which("gh") and _gh_authenticated():
        return _Backend(kind="gh")
    token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN") or ""
    if token:
        return _Backend(kind="rest", token=token)
    raise UploadError(
        "No GitHub uploader available. Either install and authenticate the GitHub CLI "
        "(`gh auth login`), or set GITHUB_TOKEN in .env with a token that has 'repo' "
        "(or 'contents: write') scope."
    )


def _gh_authenticated() -> bool:
    try:
        result = subprocess.run(["gh", "auth", "status"], capture_output=True, text=True)
        return result.returncode == 0
    except Exception:  # noqa: BLE001 - gh may be unusable.
        return False


# ---------------------------------------------------------------------------
# Repo resolution + URL prediction
# ---------------------------------------------------------------------------


def _resolve_repo() -> str:
    env_repo = os.getenv("GITHUB_REPOSITORY")
    if env_repo and "/" in env_repo:
        return env_repo
    try:
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
        )
        url = result.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        raise UploadError(f"Could not determine GitHub repo: {exc}") from exc

    match = re.search(r"github\.com[:/]+([^/]+)/(.+?)(?:\.git)?$", url)
    if not match:
        raise UploadError(
            f"Could not parse GitHub repo from remote '{url}'. Set GITHUB_REPOSITORY=owner/name."
        )
    return f"{match.group(1)}/{match.group(2)}"


def _predict_asset_url(repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{repo}/releases/download/{quote(tag)}/{quote(filename)}"


# ---------------------------------------------------------------------------
# Release + asset operations
# ---------------------------------------------------------------------------


def _ensure_release(backend: _Backend, repo: str, tag: str) -> None:
    if backend.kind == "gh":
        view = subprocess.run(["gh", "release", "view", tag, "--repo", repo], capture_output=True, text=True)
        if view.returncode == 0:
            return
        create = subprocess.run(
            [
                "gh", "release", "create", tag,
                "--repo", repo,
                "--title", "World Soccer View media",
                "--notes", "Auto-generated video assets for World Soccer View.",
            ],
            capture_output=True,
            text=True,
        )
        if create.returncode != 0:
            raise UploadError(f"gh release create failed: {create.stderr.strip()}")
        return

    import requests

    headers = _rest_headers(backend.token)
    resp = requests.get(f"{API_ROOT}/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=30)
    if resp.status_code == 200:
        return
    if resp.status_code == 401:
        raise UploadError("GitHub authentication failed (401). Check GITHUB_TOKEN scope/validity.")
    create = requests.post(
        f"{API_ROOT}/repos/{repo}/releases",
        headers=headers,
        json={
            "tag_name": tag,
            "name": "World Soccer View media",
            "body": "Auto-generated video assets for World Soccer View.",
        },
        timeout=30,
    )
    if create.status_code not in (200, 201):
        raise UploadError(f"Failed to create release '{tag}': {create.status_code} {create.text[:300]}")


def _upload_asset(backend: _Backend, repo: str, tag: str, file_path: Path) -> str:
    if not file_path.exists():
        raise UploadError(f"Video file not found: {file_path}")

    if backend.kind == "gh":
        upload = subprocess.run(
            ["gh", "release", "upload", tag, str(file_path), "--repo", repo, "--clobber"],
            capture_output=True,
            text=True,
        )
        if upload.returncode != 0:
            raise UploadError(f"gh release upload failed: {upload.stderr.strip()}")
        return _predict_asset_url(repo, tag, file_path.name)

    import requests

    headers = _rest_headers(backend.token)
    release = requests.get(
        f"{API_ROOT}/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=30
    ).json()
    release_id = release.get("id")
    if not release_id:
        raise UploadError(f"Could not resolve release id for tag '{tag}'")

    name = file_path.name
    for asset in release.get("assets", []):
        if asset.get("name") == name:
            requests.delete(
                f"{API_ROOT}/repos/{repo}/releases/assets/{asset.get('id')}",
                headers=headers,
                timeout=30,
            )

    upload_headers = dict(headers)
    upload_headers["Content-Type"] = "video/mp4"
    with file_path.open("rb") as handle:
        resp = requests.post(
            f"{UPLOADS_ROOT}/repos/{repo}/releases/{release_id}/assets",
            headers=upload_headers,
            params={"name": name},
            data=handle,
            timeout=300,
        )
    if resp.status_code not in (200, 201):
        raise UploadError(f"Asset upload failed: {resp.status_code} {resp.text[:300]}")
    return str(resp.json().get("browser_download_url") or _predict_asset_url(repo, tag, name))


def _rest_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
