"""Local web control center for World Soccer View.

Run: python3 main.py dashboard   (then open http://localhost:8770)

The dashboard is the main control panel for the full workflow: scout stories,
review and edit content, generate/regenerate preview videos, upload to public
URLs, and publish (dry-run or live) — all reading and writing the same approval
JSON files used by main.py CLI commands.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hmac
import io
import json
import os
import re
import threading
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import approval as ap

REPORTS_DIR = Path("reports")
WORKSPACE = Path.cwd().resolve()
MEDIA_EXTS = {".mp4", ".mov", ".webm", ".m4v"}
SESSION_COOKIE = "wsv_dash"
VIDEO_DIR = Path(os.getenv("VIDEO_DIR", "videos"))
_GENERATE_SEM = threading.Semaphore(1)
_UPLOAD_SEM = threading.Semaphore(1)
_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _dashboard_token() -> str:
    password = os.getenv("DASHBOARD_PASSWORD", "").strip()
    if not password:
        return ""
    return hmac.new(password.encode(), b"wsv-dashboard-v1", digestmod="sha256").hexdigest()


def _parse_cookies(header: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in header.split(";"):
        part = part.strip()
        if "=" in part:
            key, value = part.split("=", 1)
            cookies[key] = value
    return cookies


def _job_create(action: str) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {"status": "running", "ok": None, "output": "", "action": action}
    return job_id


def _job_update(job_id: str, **fields: Any) -> None:
    with _JOBS_LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(fields)


def _job_get(job_id: str) -> dict[str, Any] | None:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        return dict(job) if job else None


def _start_upload_job(action: str, file_name: str, post_id: str = "") -> dict:
    job_id = _job_create(action)
    thread = threading.Thread(
        target=_upload_job_worker,
        args=(job_id, action, file_name, post_id),
        daemon=True,
    )
    thread.start()
    return {"ok": True, "job_id": job_id, "output": "Upload started..."}


def _upload_job_worker(job_id: str, action: str, file_name: str, post_id: str) -> None:
    with _UPLOAD_SEM:
        try:
            if action == "upload_one":
                result = _upload_post(file_name, post_id=post_id, dry_run=False)
            elif action == "upload":
                result = _upload_post(file_name, post_id=None, dry_run=False)
            else:
                result = {"ok": False, "output": f"Unknown upload action: {action}"}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "output": f"Upload job failed: {exc}"}
    _job_update(job_id, status="done", **result)


def _start_video_job(action: str, file_name: str, post_id: str = "") -> dict:
    job_id = _job_create(action)
    thread = threading.Thread(
        target=_video_job_worker,
        args=(job_id, action, file_name, post_id),
        daemon=True,
    )
    thread.start()
    return {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "output": "Generating preview in background (cached media, no network wait)...",
    }


def _video_job_worker(job_id: str, action: str, file_name: str, post_id: str) -> None:
    with _GENERATE_SEM:
        try:
            if action == "generate_one":
                result = _generate_post(file_name, post_id, force=False, fast_preview=True)
            elif action == "regenerate":
                result = _generate_post(file_name, post_id, force=True, fast_preview=True)
            elif action == "generate":
                result = _generate_batch(file_name, approved_only=True, force=False)
            elif action == "generate_all":
                result = _generate_batch(file_name, approved_only=False, force=True, repair=True)
            else:
                result = {"ok": False, "output": f"Unknown video action: {action}"}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "output": f"Video job failed: {exc}"}
    _job_update(job_id, status="done", **result)


def serve(port: int = 8770, open_browser: bool = True) -> int:
    url = f"http://localhost:{port}"
    server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
    print(f"World Soccer View control center: {url}")
    if not _approval_files():
        print("No approval files yet. Open the dashboard and click Run Scout.")
    if os.getenv("DASHBOARD_PASSWORD", "").strip():
        print(f"Password protection: ON (user: {os.getenv('DASHBOARD_USER', 'admin')})")
    else:
        print("WARNING: no password set. Add DASHBOARD_PASSWORD to .env to protect the dashboard.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        server.server_close()
    return 0


def _approval_files() -> list[Path]:
    if not REPORTS_DIR.exists():
        return []
    return sorted(
        REPORTS_DIR.glob("*-buffer-approval-template.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _load_enrichment(approval_path: Path) -> list[dict[str, Any]]:
    name = approval_path.name.replace("-buffer-approval-template.json", "-soccer-content-opportunities.json")
    companion = approval_path.with_name(name)
    if not companion.exists():
        return []
    try:
        data = json.loads(companion.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    opportunities = data.get("opportunities")
    return opportunities if isinstance(opportunities, list) else []


def _load_posts(file_name: str | None) -> dict:
    files = _approval_files()
    if not files:
        return {"file": None, "files": [], "posts": []}
    target = REPORTS_DIR / file_name if file_name else files[0]
    if target.resolve() not in {f.resolve() for f in files}:
        target = files[0]
    payload = json.loads(target.read_text(encoding="utf-8"))
    enrichment = _load_enrichment(target)
    posts = []
    for index, post in enumerate(payload.get("posts", [])):
        extra = enrichment[index] if index < len(enrichment) else {}
        video_path = ap.get_video_path(post)
        has_video = bool(video_path) and (WORKSPACE / video_path).exists()
        hashtags = ap.public_field(post, "hashtags", []) or []
        if not isinstance(hashtags, list):
            hashtags = [str(hashtags)]
        posts.append(
            {
                "id": str(post.get("id", "")),
                "approved": bool(post.get("approved")),
                "published": bool(post.get("published")),
                "event_title": post.get("event_title", ""),
                "hook": ap.public_field(post, "hook", ""),
                "title": ap.public_field(post, "title", ""),
                "caption": ap.public_field(post, "caption", ""),
                "script": ap.public_field(post, "script", ""),
                "hashtags": hashtags,
                "score": ap.score(post),
                "copyright_risk": ap.copyright_risk(post),
                "posting_recommendation": ap.review_field(post, "posting_recommendation", extra.get("posting_recommendation", "")),
                "why_people_care": str(extra.get("why_people_care", "")),
                "video_path": video_path,
                "video_url": ap.get_video_url(post),
                "has_video": has_video,
            }
        )
    return {"file": target.name, "files": [f.name for f in files], "posts": posts}


def _capture_output(func, *args, **kwargs) -> tuple[int, str]:
    buffer = io.StringIO()
    try:
        with contextlib.redirect_stdout(buffer):
            code = func(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        return 1, f"{buffer.getvalue()}\nError: {exc}"
    return code, buffer.getvalue() or "(done)"


def _run_scout() -> dict:
    import main

    ns = argparse.Namespace(
        max_results_per_query=int(os.getenv("MAX_RESULTS_PER_QUERY", "8")),
        max_opportunities=int(os.getenv("MAX_OPPORTUNITIES", "8")),
        output_dir=os.getenv("OUTPUT_DIR", "reports"),
        raw_dir=os.getenv("RAW_DIR", "data/raw"),
        run_id="",
    )
    code, output = _capture_output(main.run_scout, ns)
    latest = _approval_files()[0].name if _approval_files() else None
    return {"ok": code == 0, "output": output, "file": latest}


def _resolve_file(file_name: str) -> Path | None:
    files = {f.name for f in _approval_files()}
    if file_name and file_name in files:
        return REPORTS_DIR / file_name
    if _approval_files():
        return _approval_files()[0]
    return None


def _update_post_content(
    file_name: str,
    post_id: str,
    hook: str,
    script: str,
    caption: str,
    hashtags: list[str],
) -> bool:
    target = _resolve_file(file_name)
    if target is None:
        return False
    payload = json.loads(target.read_text(encoding="utf-8"))
    changed = False
    for post in payload.get("posts", []):
        if str(post.get("id", "")) != post_id:
            continue
        ap.set_public_field(post, "hook", hook)
        ap.set_public_field(post, "script", script)
        ap.set_public_field(post, "caption", caption)
        ap.set_public_field(post, "hashtags", hashtags)
        changed = True
        break
    if changed:
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return changed


def _generate_post(file_name: str, post_id: str, *, force: bool = False, fast_preview: bool = False) -> dict:
    from video_generator import (
        VideoDependencyError,
        VideoMetadataError,
        dependencies_available,
        generate_video,
    )

    target = _resolve_file(file_name)
    if target is None:
        return {"ok": False, "output": "No approval file found."}
    if not dependencies_available():
        from video_generator import INSTALL_HINT

        return {"ok": False, "output": f"Video dependencies missing.\n\n{INSTALL_HINT}"}

    payload = json.loads(target.read_text(encoding="utf-8"))
    post = next((p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id), None)
    if post is None:
        return {"ok": False, "output": f"Post not found: {post_id}"}

    existing = ap.get_video_path(post)
    if existing and (WORKSPACE / existing).exists() and not force:
        return {
            "ok": True,
            "output": f"Video already exists: {existing}\nUse Regenerate to overwrite.",
        }

    if force:
        from youtube import repair_post_public_content

        event_title = str(post.get("event_title") or ap.public_field(post, "title", "")).strip()
        links = ap.review_field(post, "source_links", []) or []
        summary = ""
        run_id = target.name.split("-buffer-approval")[0]
        raw_path = WORKSPACE / "data" / "raw" / f"{run_id}-ranked-source-stories.json"
        if raw_path.exists():
            for item in json.loads(raw_path.read_text(encoding="utf-8")):
                if not isinstance(item, dict):
                    continue
                if str(item.get("title", "")).strip().lower() == event_title.lower():
                    summary = str(item.get("summary", "")).strip()
                    break
                if str(item.get("url", "")).strip() in links:
                    summary = str(item.get("summary", "")).strip()
                    break
        repair_post_public_content(post, summary=summary)

    spec = ap.post_to_video_spec(post)
    output = VIDEO_DIR / f"{post_id}.mp4"
    try:
        result = generate_video(spec, output, fast_preview=fast_preview, post=post)
        ap.set_video_path(post, str(result.output))
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
        mode = "fast preview" if fast_preview else "full render"
        return {
            "ok": True,
            "output": (
                f"Generated {result.output} ({mode})\n"
                f"metadata check: {result.metadata_check}\n"
                f"voiceover: {'yes' if result.voice_used else 'no'}\n"
                f"music: {'yes' if result.music_used else 'no'}"
            ),
        }
    except VideoMetadataError as exc:
        return {"ok": False, "output": f"BLOCKED {post_id}: {exc}"}
    except VideoDependencyError as exc:
        return {"ok": False, "output": f"Video generation unavailable: {exc}"}
    except Exception as exc:  # noqa: BLE001
        name = type(exc).__name__
        if name == "ClipRelevanceError":
            return {
                "ok": False,
                "output": (
                    f"No script-matched soccer visuals for {post_id}. "
                    f"Try Regenerate after scouting, or approve a story with cached team/player media.\n\n{exc}"
                ),
            }
        if name == "ScriptError":
            return {"ok": False, "output": f"Script blocked {post_id}: {exc}"}
        return {"ok": False, "output": f"Failed to generate video for {post_id}: {exc}"}


def _generate_batch(
    file_name: str,
    *,
    approved_only: bool,
    force: bool,
    repair: bool = False,
) -> dict:
    from video_generator import VideoDependencyError, VideoMetadataError, dependencies_available, generate_video

    target = _resolve_file(file_name)
    if target is None:
        return {"ok": False, "output": "No approval file found."}
    if not dependencies_available():
        from video_generator import INSTALL_HINT

        return {"ok": False, "output": f"Video dependencies missing.\n\n{INSTALL_HINT}"}

    if repair:
        from youtube import repair_approval_file

        repaired = repair_approval_file(target)
    else:
        repaired = 0

    payload = json.loads(target.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    targets = [p for p in posts if bool(p.get("approved"))] if approved_only else list(posts)
    if not targets:
        return {"ok": False, "output": "No posts to generate."}

    lines: list[str] = []
    if repaired:
        lines.append(f"Repaired {repaired} post(s).")
    generated = 0
    for post in targets:
        post_id = str(post.get("id", ""))
        existing = ap.get_video_path(post)
        if existing and (WORKSPACE / existing).exists() and not force:
            lines.append(f"Skipping {post_id} (video exists).")
            continue
        if force:
            from youtube import repair_post_public_content

            repair_post_public_content(post)
        spec = ap.post_to_video_spec(post)
        output = VIDEO_DIR / f"{post_id}.mp4"
        try:
            result = generate_video(spec, output, fast_preview=True, post=post)
            ap.set_video_path(post, str(result.output))
            generated += 1
            lines.append(f"Generated {result.output}")
        except (VideoMetadataError, VideoDependencyError) as exc:
            lines.append(f"BLOCKED {post_id}: {exc}")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"FAILED {post_id}: {exc}")

    target.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    lines.append(f"\nGenerated {generated} video(s) (fast preview).")
    return {"ok": generated > 0, "output": "\n".join(lines)}


def _upload_post(file_name: str, post_id: str | None = None, *, dry_run: bool = False) -> dict:
    from uploader import UploadError, upload_videos

    target = _resolve_file(file_name)
    if target is None:
        return {"ok": False, "output": "No approval file found."}

    payload = json.loads(target.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if post_id:
        posts = [p for p in posts if str(p.get("id", "")) == post_id]
    missing = [
        str(p.get("id", ""))
        for p in posts
        if not ap.get_video_url(p)
        and (not ap.get_video_path(p) or not (WORKSPACE / ap.get_video_path(p)).exists())
    ]
    if missing:
        return {
            "ok": False,
            "output": (
                "No local video to upload for: "
                + ", ".join(missing)
                + "\nGenerate a preview first, then upload."
            ),
        }

    try:
        results = upload_videos(str(target), dry_run=dry_run, post_id=post_id)
    except UploadError as exc:
        return {"ok": False, "output": f"Upload error: {exc}"}
    if not results:
        return {"ok": True, "output": "Nothing to upload (generate a video first, or video_url already set)."}
    lines = []
    ok = True
    for result in results:
        if result.status == "failed":
            ok = False
            lines.append(f"FAILED {result.post_id}: {result.error}")
        elif result.status == "dry_run":
            lines.append(f"WOULD UPLOAD {result.post_id}: {result.video_path}\n  -> {result.video_url}")
        else:
            lines.append(f"UPLOADED {result.post_id}: {result.video_url}")
    return {"ok": ok, "output": "\n".join(lines)}


def _publish_posts(file_name: str, *, dry_run: bool) -> dict:
    import main

    target = _resolve_file(file_name)
    if target is None:
        return {"ok": False, "output": "No approval file found."}
    ns = argparse.Namespace(approval_file=str(target), dry_run=dry_run, execute=not dry_run)
    code, output = _capture_output(main.run_publish, ns)
    return {"ok": code == 0, "output": output}


def _publish_one(file_name: str, post_id: str, *, dry_run: bool) -> dict:
    target = _resolve_file(file_name)
    if target is None:
        return {"ok": False, "output": "No approval file found."}
    try:
        import buffer

        results = buffer.publish_post(str(target), post_id, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "output": f"Error: {exc}"}
    if not results:
        return {"ok": False, "output": "Nothing was published."}
    lines, ok = [], True
    for result in results:
        if result.status in {"posted", "dry_run"}:
            lines.append(f"{result.status.upper()} {result.post_id} {result.event_title}")
            if dry_run and result.response:
                lines.append(json.dumps(result.response, indent=2))
        elif result.status == "skipped":
            ok = False
            lines.append(f"SKIPPED {result.post_id}: {result.error}")
        else:
            ok = False
            lines.append(f"FAILED {result.post_id}: {result.error}")
    return {"ok": ok if dry_run else ok, "output": "\n".join(lines)}


def _run_pipeline_step(action: str, file_name: str, post_id: str = "") -> dict:
    import main

    target = _resolve_file(file_name)
    if action != "scout" and target is None:
        return {"ok": False, "output": "No approval file found. Run Scout first."}

    if action == "scout":
        return _run_scout()
    if action == "generate":
        return _start_video_job("generate", file_name)
    if action == "generate_all":
        return _start_video_job("generate_all", file_name)
    if action == "repair_all":
        from youtube import repair_approval_file

        repaired = repair_approval_file(target)
        return {"ok": True, "output": f"Repaired public content for {repaired} post(s). Refresh to preview."}
    if action == "generate_one":
        return _start_video_job("generate_one", file_name, post_id)
    if action == "regenerate":
        return _start_video_job("regenerate", file_name, post_id)
    if action == "upload":
        return _start_upload_job("upload", file_name)
    if action == "upload_one":
        return _start_upload_job("upload_one", file_name, post_id)
    if action == "publish_dry":
        return _publish_posts(file_name, dry_run=True)
    if action == "publish_live":
        return _publish_posts(file_name, dry_run=False)
    return {"ok": False, "output": f"Unknown action: {action}"}


def _set_decision(file_name: str, post_id: str, approved: bool) -> bool:
    target = _resolve_file(file_name)
    if target is None:
        return False
    payload = json.loads(target.read_text(encoding="utf-8"))
    changed = False
    for post in payload.get("posts", []):
        if str(post.get("id", "")) == post_id:
            post["approved"] = approved
            changed = True
            break
    if changed:
        target.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return changed


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _authed(self) -> bool:
        password = os.getenv("DASHBOARD_PASSWORD", "").strip()
        if not password:
            return True
        token = _dashboard_token()
        if token and _parse_cookies(self.headers.get("Cookie", "")).get(SESSION_COOKIE) == token:
            return True
        user = os.getenv("DASHBOARD_USER", "admin")
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            decoded = base64.b64decode(header[6:]).decode("utf-8")
        except Exception:  # noqa: BLE001
            return False
        supplied_user, _, supplied_pw = decoded.partition(":")
        return hmac.compare_digest(supplied_user, user) and hmac.compare_digest(supplied_pw, password)

    def _media_authed(self, token: str = "") -> bool:
        if self._authed():
            return True
        expected = _dashboard_token()
        return bool(expected and token and hmac.compare_digest(token, expected))

    def _session_cookie_header(self) -> str | None:
        token = _dashboard_token()
        if not token:
            return None
        return f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"

    def _require_auth(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="World Soccer View"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or "0")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return {}

    def do_GET(self) -> None:
        if not self._authed():
            self._require_auth()
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send(200, "text/html; charset=utf-8", _page_html().encode("utf-8"), set_session=True)
        elif parsed.path == "/api/posts":
            params = parse_qs(parsed.query)
            data = _load_posts(params.get("file", [None])[0])
            self._send(200, "application/json", json.dumps(data).encode("utf-8"), set_session=True)
        elif parsed.path == "/api/job":
            job_id = parse_qs(parsed.query).get("job_id", [""])[0]
            job = _job_get(job_id)
            if not job:
                self._send_json({"ok": False, "status": "missing", "output": "Unknown job."}, status=404)
            else:
                self._send_json(job)
        elif parsed.path == "/media":
            params = parse_qs(parsed.query)
            if not self._media_authed(params.get("token", [""])[0]):
                self._require_auth()
                return
            self._serve_media(params.get("path", [""])[0])
        else:
            self._send(404, "text/plain", b"Not found")

    def do_POST(self) -> None:
        if not self._authed():
            self._require_auth()
            return
        path = urlparse(self.path).path
        body = self._read_json_body()

        if path == "/api/decision":
            ok = _set_decision(str(body.get("file", "")), str(body.get("id", "")), bool(body.get("approved")))
            self._send_json({"ok": ok}, status=200 if ok else 400)
        elif path == "/api/edit":
            raw_tags = body.get("hashtags", [])
            if isinstance(raw_tags, str):
                hashtags = [t.strip() for t in re.split(r"[\n,]+", raw_tags) if t.strip()]
            elif isinstance(raw_tags, list):
                hashtags = [str(t).strip() for t in raw_tags if str(t).strip()]
            else:
                hashtags = []
            ok = _update_post_content(
                str(body.get("file", "")),
                str(body.get("id", "")),
                str(body.get("hook", "")),
                str(body.get("script", "")),
                str(body.get("caption", "")),
                hashtags,
            )
            self._send_json({"ok": ok}, status=200 if ok else 400)
        elif path == "/api/run":
            result = _run_pipeline_step(
                str(body.get("action", "")),
                str(body.get("file", "")),
                str(body.get("id", "")),
            )
            self._send_json(result)
        elif path == "/api/publish_one":
            result = _publish_one(
                str(body.get("file", "")),
                str(body.get("id", "")),
                dry_run=bool(body.get("dry_run", False)),
            )
            self._send_json(result)
        else:
            self._send(404, "text/plain", b"Not found")

    def _send_json(self, data: dict, status: int = 200) -> None:
        self._send(status, "application/json", json.dumps(data).encode("utf-8"), set_session=True)

    def _serve_media(self, rel_path: str) -> None:
        if not rel_path:
            self._send(400, "text/plain", b"missing path")
            return
        target = (WORKSPACE / rel_path).resolve()
        if not str(target).startswith(str(WORKSPACE)) or not target.is_file() or target.suffix.lower() not in MEDIA_EXTS:
            self._send(403, "text/plain", b"forbidden")
            return
        size = target.stat().st_size
        range_header = self.headers.get("Range")
        with target.open("rb") as handle:
            if range_header:
                match = re.match(r"bytes=(\d+)-(\d*)", range_header)
                start = int(match.group(1)) if match else 0
                end = int(match.group(2)) if match and match.group(2) else size - 1
                end = min(end, size - 1)
                handle.seek(start)
                chunk = handle.read(end - start + 1)
                self.send_response(206)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.send_header("Content-Length", str(len(chunk)))
                self.end_headers()
                self.wfile.write(chunk)
            else:
                data = handle.read()
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                self.wfile.write(data)

    def _send(self, status: int, content_type: str, body: bytes, *, set_session: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if set_session:
            cookie = self._session_cookie_header()
            if cookie:
                self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)


def _page_html() -> str:
    return _PAGE.replace("__MEDIA_TOKEN__", _dashboard_token())


_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>World Soccer View - Control Center</title>
<style>
  :root { color-scheme: dark; --green:#2ecc71; --red:#ff3b30; --border:#1d2630; --muted:#8c96a2; }
  * { box-sizing: border-box; }
  body { margin:0; font-family:-apple-system,system-ui,sans-serif; background:#0b0f14; color:#e8edf2; }
  header { position:sticky; top:0; background:#0b0f14; border-bottom:1px solid var(--border); padding:16px 20px; z-index:5; }
  h1 { font-size:18px; margin:0 0 6px; }
  .accent { color:var(--green); }
  .meta { color:var(--muted); font-size:13px; }
  .summary.loading::after { content:' ...'; animation: pulse 1s infinite; }
  @keyframes pulse { 50% { opacity:.4; } }
  .workflow { margin-top:12px; display:flex; gap:8px; flex-wrap:wrap; }
  .workflow button, .card-actions button, .card-actions-secondary button {
    background:#16202b; color:#e8edf2; border:1px solid #28333f; border-radius:9px;
    padding:8px 12px; cursor:pointer; font-size:13px; font-weight:600;
  }
  .workflow button:hover, .card-actions button:hover { border-color:var(--green); }
  .workflow button:disabled, .card-actions button:disabled { opacity:.45; cursor:default; }
  .workflow .danger { border-color:#5a2020; color:#ff9b95; }
  .workflow .danger:hover { border-color:var(--red); }
  .files { margin-top:10px; display:flex; gap:8px; flex-wrap:wrap; }
  .files button { background:#141b24; color:#cfd6de; border:1px solid var(--border); border-radius:8px; padding:6px 10px; cursor:pointer; font-size:12px; }
  .files button.active { border-color:var(--green); color:var(--green); }
  .log-panel { margin:16px 20px 0; background:#0c1117; border:1px solid var(--border); border-radius:10px; overflow:hidden; }
  .log-head { padding:8px 12px; font-size:12px; color:var(--muted); border-bottom:1px solid var(--border); display:flex; justify-content:space-between; }
  .log-head button { background:none; border:none; color:var(--muted); cursor:pointer; font-size:12px; }
  .runlog { margin:0; padding:12px; white-space:pre-wrap; font-family:ui-monospace,Menlo,monospace; font-size:12px; color:#aeb7c2; max-height:180px; overflow:auto; min-height:48px; }
  .empty { grid-column:1/-1; text-align:center; padding:60px 20px; color:var(--muted); }
  .empty strong { display:block; color:#fff; font-size:18px; margin-bottom:8px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(360px,1fr)); gap:18px; padding:20px; }
  .card { background:#11171f; border:1px solid var(--border); border-radius:14px; overflow:hidden; display:flex; flex-direction:column; }
  .card.approved { border-color:var(--green); box-shadow:0 0 0 1px var(--green) inset; }
  .card.rejected { opacity:.72; }
  video { width:100%; background:#000; aspect-ratio:9/16; object-fit:cover; }
  .novid { aspect-ratio:9/16; display:flex; align-items:center; justify-content:center; color:var(--muted); text-align:center; padding:20px; background:#0c1117; font-size:13px; }
  .body { padding:14px; display:flex; flex-direction:column; gap:8px; }
  .title { font-weight:700; font-size:15px; }
  .badges { display:flex; gap:8px; flex-wrap:wrap; font-size:12px; }
  .badge { background:#141b24; border:1px solid var(--border); border-radius:6px; padding:2px 8px; color:#aeb7c2; }
  .why { color:#aeb7c2; font-size:12px; line-height:1.4; }
  label { font-size:11px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; margin-top:4px; }
  textarea, input[type=text] {
    width:100%; background:#0c1117; color:#e8edf2; border:1px solid #28333f;
    border-radius:8px; padding:8px; font-size:13px; font-family:inherit; resize:vertical;
  }
  textarea { min-height:54px; }
  textarea.script { min-height:72px; }
  .card-actions, .card-actions-secondary { display:flex; gap:8px; flex-wrap:wrap; margin-top:4px; }
  .card-actions button.approve { background:var(--green); color:#06210f; border-color:var(--green); flex:1; }
  .card-actions button.reject { flex:1; }
  .card-actions-secondary button.save { border-color:#3a6ea5; }
  .card-actions-secondary button.live { border-color:#5a2020; color:#ff9b95; }
  .status { font-size:12px; min-height:16px; color:var(--muted); }
  .status.ok { color:var(--green); }
  .status.err { color:#ff9b95; }
</style>
</head>
<body>
<header>
  <h1><span class="accent">World Soccer View</span> &mdash; Control Center</h1>
  <div class="meta summary loading" id="summary">Loading stories...</div>
  <div class="workflow" id="workflow">
    <button onclick="runGlobal('scout', this)">1. Run Scout</button>
    <button onclick="runGlobal('repair_all', this)">Repair All Copy</button>
    <button onclick="runGlobal('generate_all', this)">Rebuild All Shorts</button>
    <button onclick="runGlobal('generate', this)">Generate All Approved</button>
    <button onclick="runGlobal('upload', this)">Upload All Videos</button>
    <button onclick="runGlobal('publish_dry', this)">Publish Dry Run</button>
    <button class="danger" onclick="runGlobal('publish_live', this)">Publish Live</button>
  </div>
  <div class="files" id="files"></div>
</header>
<div class="log-panel">
  <div class="log-head"><span>Activity log</span><button type="button" onclick="clearLog()">Clear</button></div>
  <pre class="runlog" id="runlog">Ready.</pre>
</div>
<div class="grid" id="grid"></div>
<script>
let currentFile = null;
let loading = false;
const mediaToken = "__MEDIA_TOKEN__";
const fetchOpts = { credentials: 'same-origin' };

function setSummary(text, isLoading) {
  const el = document.getElementById('summary');
  el.textContent = text;
  el.classList.toggle('loading', !!isLoading);
}
function appendLog(text) {
  const log = document.getElementById('runlog');
  const stamp = new Date().toLocaleTimeString();
  log.textContent = `[${stamp}] ${text}\n\n` + log.textContent;
}
function clearLog() { document.getElementById('runlog').textContent = 'Log cleared.'; }
function setBusy(busy) {
  loading = busy;
  document.querySelectorAll('#workflow button').forEach(b => { b.disabled = busy; });
}

async function api(path, body, method='POST') {
  const opts = { ...fetchOpts, method };
  if (body && method !== 'GET') {
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(path, opts);
  if (!res.ok && res.status === 401) throw new Error('Session expired. Refresh and sign in again.');
  return res.json();
}

async function pollJob(jobId, statusEl) {
  for (let i = 0; i < 900; i++) {
    await new Promise(r => setTimeout(r, 2000));
    const data = await api('/api/job?job_id=' + encodeURIComponent(jobId), null, 'GET');
    if (statusEl) {
      const label = data.action && String(data.action).startsWith('upload') ? 'Uploading' : 'Generating preview';
      statusEl.textContent = label + '... (' + ((i + 1) * 2) + 's)';
    }
    if (data.status === 'done') return data;
  }
  throw new Error('Job timed out after 30 minutes.');
}

async function load(file) {
  setSummary('Loading stories...', true);
  try {
    const url = '/api/posts' + (file ? ('?file=' + encodeURIComponent(file)) : '');
    const res = await fetch(url, fetchOpts);
    if (!res.ok) {
      setSummary(res.status === 401 ? 'Session expired. Refresh and sign in again.' : 'Failed to load (HTTP ' + res.status + ').', false);
      return;
    }
    const data = await res.json();
    currentFile = data.file;
    renderFiles(data.files, data.file);
    renderPosts(data.posts);
    if (!data.file) {
      setSummary('No approval file yet.', false);
    } else if (!data.posts.length) {
      setSummary(data.file + ' — No stories yet. Click Run Scout.', false);
    } else {
      const approved = data.posts.filter(p => p.approved).length;
      const withVideo = data.posts.filter(p => p.has_video).length;
      setSummary(`${data.file} — ${data.posts.length} stories, ${approved} approved, ${withVideo} with video`, false);
    }
  } catch (e) {
    setSummary('Failed to load: ' + e, false);
  }
}

function renderFiles(files, active) {
  const el = document.getElementById('files');
  el.innerHTML = '';
  if (!files.length) return;
  files.forEach(f => {
    const b = document.createElement('button');
    b.textContent = f.replace('-buffer-approval-template.json','');
    if (f === active) b.className = 'active';
    b.onclick = () => load(f);
    el.appendChild(b);
  });
}

function renderPosts(posts) {
  const grid = document.getElementById('grid');
  grid.innerHTML = '';
  if (!posts.length) {
    grid.innerHTML = '<div class="empty"><strong>No stories yet.</strong>Click <em>Run Scout</em> above to find viral soccer stories.</div>';
    return;
  }
  posts.forEach(p => grid.appendChild(buildCard(p)));
}

function buildCard(p) {
  const c = document.createElement('div');
  c.className = 'card' + (p.approved ? ' approved' : '');
  const cacheBust = p.has_video ? ('&t=' + Date.now()) : '';
  const tokenQs = mediaToken ? ('&token=' + encodeURIComponent(mediaToken)) : '';
  const media = p.has_video
    ? `<video controls preload="metadata" src="/media?path=${encodeURIComponent(p.video_path)}${tokenQs}${cacheBust}"></video>`
    : `<div class="novid">No preview video yet.<br>Click <strong>Generate Preview</strong> below.</div>`;
  const tags = (p.hashtags || []).join('\n');
  c.innerHTML = `
    ${media}
    <div class="body">
      <div class="title">${esc(p.event_title || p.title || p.id)}</div>
      <div class="badges">
        <span class="badge">score ${p.score}/10</span>
        <span class="badge">risk ${esc(p.copyright_risk || '?')}</span>
        ${p.posting_recommendation ? `<span class="badge">${esc(p.posting_recommendation)}</span>` : ''}
        ${p.published ? '<span class="badge" style="border-color:#ff3b30;color:#ff7a72">PUBLISHED</span>' : ''}
        ${p.approved ? '<span class="badge" style="border-color:#2ecc71;color:#2ecc71">APPROVED</span>' : ''}
      </div>
      ${p.why_people_care ? `<div class="why">${esc(p.why_people_care)}</div>` : ''}
      <label>Hook</label><input type="text" class="fld-hook" value="${escAttr(p.hook)}">
      <label>Script</label><textarea class="fld-script script">${esc(p.script)}</textarea>
      <label>Caption</label><textarea class="fld-caption">${esc(p.caption)}</textarea>
      <label>Hashtags (one per line)</label><textarea class="fld-hashtags">${esc(tags)}</textarea>
      <div class="card-actions-secondary">
        <button class="save">Save edits</button>
        <button class="btn-gen">Generate Preview</button>
        <button class="btn-regen">Regenerate Video</button>
        <button class="btn-upload">Upload Video</button>
      </div>
      <div class="card-actions">
        <button class="approve">${p.approved ? 'Approved ✓' : 'Approve'}</button>
        <button class="reject">Reject</button>
      </div>
      <div class="card-actions-secondary">
        <button class="btn-dry">Publish Dry Run</button>
        <button class="btn-live">Publish Live</button>
      </div>
      <div class="status"></div>
    </div>`;
  c.querySelector('.approve').onclick = () => decide(p, true, c, c.querySelector('.status'));
  c.querySelector('.reject').onclick = () => decide(p, false, c, c.querySelector('.status'));
  c.querySelector('.save').onclick = (e) => saveEdits(e.target);
  c.querySelector('.btn-gen').onclick = (e) => runPost('generate_one', p.id, e.target);
  c.querySelector('.btn-regen').onclick = (e) => runPost('regenerate', p.id, e.target);
  c.querySelector('.btn-upload').onclick = (e) => runPost('upload_one', p.id, e.target);
  c.querySelector('.btn-dry').onclick = (e) => publishPost(p.id, true, e.target);
  const liveBtn = c.querySelector('.btn-live');
  liveBtn.classList.add('live');
  if (p.published) liveBtn.disabled = true;
  liveBtn.onclick = (e) => publishPost(p.id, false, e.target);
  c._post = p;
  return c;
}

function cardFields(card) {
  return {
    hook: card.querySelector('.fld-hook').value,
    script: card.querySelector('.fld-script').value,
    caption: card.querySelector('.fld-caption').value,
    hashtags: card.querySelector('.fld-hashtags').value,
  };
}

async function saveEdits(btn) {
  const card = btn.closest('.card');
  const p = card._post;
  const fields = cardFields(card);
  const status = card.querySelector('.status');
  btn.disabled = true; status.textContent = 'Saving...'; status.className = 'status';
  try {
    const data = await api('/api/edit', { file: currentFile, id: p.id, ...fields });
    status.textContent = data.ok ? 'Edits saved.' : 'Save failed.';
    status.className = 'status' + (data.ok ? ' ok' : ' err');
    if (data.ok) appendLog(`Saved edits for ${p.id}`);
  } catch (e) {
    status.textContent = String(e); status.className = 'status err';
  } finally { btn.disabled = false; }
}

async function decide(p, approved, card, status) {
  try {
    const data = await api('/api/decision', { file: currentFile, id: p.id, approved });
    if (data.ok) {
      p.approved = approved;
      card.classList.toggle('approved', approved);
      card.querySelector('.approve').textContent = approved ? 'Approved ✓' : 'Approve';
      status.textContent = approved ? 'Approved.' : 'Rejected.';
      status.className = 'status ok';
      appendLog(`${approved ? 'Approved' : 'Rejected'} ${p.id}`);
      load(currentFile);
    } else {
      status.textContent = 'Failed to save decision.'; status.className = 'status err';
    }
  } catch (e) {
    status.textContent = String(e); status.className = 'status err';
  }
}

async function runPost(action, postId, btn) {
  const card = btn.closest('.card');
  const status = card ? card.querySelector('.status') : null;
  const label = btn.textContent;
  btn.disabled = true; btn.textContent = 'Working...';
  const isUpload = action.startsWith('upload');
  if (status) { status.textContent = isUpload ? 'Uploading...' : 'Starting preview...'; status.className = 'status'; }
  appendLog(`Running ${action} for ${postId}...`);
  try {
    const start = await api('/api/run', { action, file: currentFile, id: postId });
    const data = start.job_id ? await pollJob(start.job_id, status) : start;
    appendLog((data.ok ? '[done] ' : '[issue] ') + action + ' / ' + postId + '\n' + (data.output || ''));
    if (status) {
      status.textContent = data.ok ? (isUpload ? 'Uploaded.' : 'Preview ready.') : 'Finished with issues — see log.';
      status.className = 'status' + (data.ok ? ' ok' : ' err');
    }
    await load(currentFile);
  } catch (e) {
    appendLog('Error: ' + e);
    if (status) { status.textContent = String(e); status.className = 'status err'; }
  } finally {
    btn.disabled = false; btn.textContent = label;
  }
}

async function runGlobal(action, btn) {
  if (action === 'publish_live') {
    if (!confirm('Publish ALL approved stories LIVE to Buffer/YouTube now?\n\nThis cannot be undone. Only click OK if you are sure.')) return;
    if (!confirm('Final confirmation: go live with all approved posts?')) return;
  }
  if (action === 'scout') {
    if (!confirm('Run Scout now? This finds new viral soccer stories and creates a new approval file.')) return;
  }
  const label = btn.textContent;
  setBusy(true); btn.textContent = 'Working...';
  appendLog('Running ' + action + '...');
  try {
    const start = await api('/api/run', { action, file: currentFile });
    if (start.file) currentFile = start.file;
    const data = start.job_id ? await pollJob(start.job_id, null) : start;
    appendLog((data.ok ? '[done] ' : '[issue] ') + action + '\n' + (data.output || ''));
    await load(currentFile);
  } catch (e) {
    appendLog('Error: ' + e);
  } finally {
    setBusy(false); btn.textContent = label;
  }
}

async function publishPost(postId, dryRun, btn) {
  const card = btn.closest('.card');
  const p = card._post;
  const status = card.querySelector('.status');
  if (!dryRun) {
    if (!confirm(`Publish "${p.event_title || p.id}" LIVE to YouTube via Buffer now?`)) return;
    if (!confirm('Final confirmation: publish this short live?')) return;
  }
  const label = btn.textContent;
  btn.disabled = true; btn.textContent = dryRun ? 'Dry running...' : 'Publishing...';
  status.textContent = ''; status.className = 'status';
  appendLog((dryRun ? 'Dry-run publish' : 'LIVE publish') + ' for ' + postId + '...');
  try {
    const data = await api('/api/publish_one', { file: currentFile, id: postId, dry_run: dryRun });
    appendLog((data.ok ? '[done] ' : '[issue] ') + data.output);
    status.textContent = data.ok ? (dryRun ? 'Dry run complete.' : 'Published.') : 'See activity log.';
    status.className = 'status' + (data.ok ? ' ok' : ' err');
    await load(currentFile);
  } catch (e) {
    appendLog('Error: ' + e);
    status.textContent = String(e); status.className = 'status err';
  } finally {
    btn.disabled = p.published && !dryRun; btn.textContent = label;
  }
}

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function escAttr(s) { return esc(s).replace(/"/g, '&quot;'); }

load();
</script>
</body>
</html>"""
