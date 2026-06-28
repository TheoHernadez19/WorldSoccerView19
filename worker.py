"""Continuous live worker for World Soccer View.

Runs forever. On a loop it:
  1. Periodically scouts new stories (builds approval queues).
  2. Optionally auto-approves high-scoring posts (WORKER_AUTO_APPROVE=true).
  3. For every approved + unpublished post:
     generates the video (if missing) -> uploads to a public URL (if missing)
     -> publishes LIVE through Buffer (rate-limited), then marks it published.

Intervals (env):
  WORKER_POLL_SEC              seconds between cycles (default 60)
  WORKER_SCOUT_MIN             minutes between scouts (default 180; 0 disables)
  WORKER_PUBLISH_INTERVAL_MIN  minutes between live publishes (default 60; 0 = no limit)
  WORKER_AUTO_APPROVE          auto-approve high-scoring posts each cycle (default true)
  AUTO_APPROVE_SCORE           minimum score for auto-approve (default 8.5)
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv() -> bool:
        return False

REPORTS_DIR = Path("reports")
LOG_PATH = Path("data") / "worker.log"
STATE_PATH = Path("data") / "worker-state.json"
PID_PATH = Path("data") / "worker.pid"
MAX_MEDIA_RETRIES = int(os.getenv("WORKER_MAX_MEDIA_RETRIES", "3"))


def run_worker(poll_sec: int, scout_min: int, initial_scout: bool) -> int:
    load_dotenv()
    if not _acquire_worker_lock():
        return 0
    publish_min = int(os.getenv("WORKER_PUBLISH_INTERVAL_MIN", "60"))
    auto_approve = _env_bool("WORKER_AUTO_APPROVE", default=True)
    mode = "auto-approve ON" if auto_approve else "manual approval via dashboard"
    rate = f"publish every {publish_min}min" if publish_min > 0 else "publish unlimited"
    _log(f"Worker started. poll={poll_sec}s scout={scout_min}min {rate} ({mode}).")
    last_scout = 0.0
    if not initial_scout:
        last_scout = time.time()

    try:
        while True:
            now = time.time()
            try:
                if scout_min > 0 and (now - last_scout) >= scout_min * 60:
                    _scout(auto_approve=auto_approve)
                    last_scout = now
                _process_all(publish_interval_min=publish_min)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive.
                _log(f"Cycle error: {exc}")
            time.sleep(max(5, poll_sec))
    except KeyboardInterrupt:
        _log("Worker stopped.")
    finally:
        _release_worker_lock()
    return 0


def _acquire_worker_lock() -> bool:
    PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    if PID_PATH.exists():
        try:
            old_pid = int(PID_PATH.read_text(encoding="utf-8").strip())
            os.kill(old_pid, 0)
            _log(f"Worker already running (pid {old_pid}). Exiting.")
            return False
        except (OSError, ValueError):
            pass
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    return True


def _release_worker_lock() -> None:
    if not PID_PATH.exists():
        return
    try:
        if int(PID_PATH.read_text(encoding="utf-8").strip()) == os.getpid():
            PID_PATH.unlink()
    except (OSError, ValueError):
        pass


def _scout(*, auto_approve: bool) -> None:
    import main

    _log("Scouting new stories...")
    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M-utc")

    ns = argparse.Namespace(
        max_results_per_query=int(os.getenv("MAX_RESULTS_PER_QUERY", "8")),
        max_opportunities=int(os.getenv("MAX_OPPORTUNITIES", "8")),
        output_dir=os.getenv("OUTPUT_DIR", "reports"),
        raw_dir=os.getenv("RAW_DIR", "data/raw"),
        run_id=run_id,
    )
    code = main.run_scout(ns)
    _log(f"Scout finished (exit {code}).")
    if auto_approve and code == 0:
        approval_files = _approval_files()
        total = 0
        for approval_file in approval_files[:3]:
            count = _auto_approve_file(approval_file)
            total += count
        if total:
            _log(f"Auto-approved {total} post(s) across latest approval file(s).")


def _auto_approve_file(approval_file: Path) -> int:
    import approval as ap

    threshold = float(os.getenv("AUTO_APPROVE_SCORE", "8.5"))
    allowed_risks = {
        item.strip().lower()
        for item in os.getenv("WORKER_AUTO_APPROVE_RISK", "low,medium").split(",")
        if item.strip()
    }
    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    published_fps = _published_story_fingerprints()
    approved = 0
    skipped = 0
    for post in posts:
        if post.get("published"):
            continue
        fp = ap.story_fingerprint(post)
        if fp in published_fps:
            if _mark_duplicate_skipped(approval_file, post, fp):
                skipped += 1
            continue
        score = ap.score(post)
        risk = ap.copyright_risk(post)
        has_script = bool(str(ap.public_field(post, "script", "")).strip())
        eligible = score >= threshold and risk in allowed_risks and has_script
        if eligible and not post.get("approved"):
            post["approved"] = True
            approved += 1
            _log(f"  auto-approved {post.get('id')} (score {score}, risk {risk})")
    if approved or skipped:
        approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    if skipped:
        _log(f"  skipped {skipped} duplicate stor(y/ies) already published in {approval_file.name}")
    return approved


def _process_all(*, publish_interval_min: int) -> None:
    import approval as ap
    import buffer
    import main

    if _env_bool("WORKER_AUTO_APPROVE", default=True):
        _auto_approve_recent()

    if _buffer_cooldown_remaining() > 0:
        return

    pending = _pending_posts()
    if not pending:
        return

    ready = [(path, post) for path, post in pending if ap.get_video_url(post)]
    backlog = [
        (path, post)
        for path, post in pending
        if not ap.get_video_url(post)
        and _media_reject_count(str(post.get("id", ""))) < MAX_MEDIA_RETRIES
    ]
    if not ready and not backlog and pending:
        blocked = [
            str(post.get("id", ""))
            for _, post in pending
            if _media_reject_count(str(post.get("id", ""))) >= MAX_MEDIA_RETRIES
        ]
        if blocked:
            _log(
                f"All {len(pending)} pending post(s) blocked by media validation "
                f"({len(blocked)} deprioritized): {', '.join(blocked[:3])}..."
            )
        return

    if ready and (publish_interval_min <= 0 or _publish_interval_elapsed(publish_interval_min)):
        for approval_file, post in ready:
            post_id = str(post.get("id", ""))
            if _publish_failed_recently(post_id):
                _log(f"  skip {post_id}: recent publish failure (bad video_url?)")
                continue
            media_issues = _validate_post_media(post_id, post)
            if media_issues:
                _log(
                    f"  skip {post_id} (score {ap.score(post):.1f}): "
                    f"media rejected — {'; '.join(media_issues[:3])}"
                )
                _clear_post_media(approval_file, post_id, media_issues)
                continue
            _log(
                f"{approval_file.name}: publishing ready post {post_id} "
                f"(score {ap.score(post):.1f})."
            )
            try:
                results = buffer.publish_post(str(approval_file), post_id, dry_run=False)
            except buffer.BufferRateLimitError as exc:
                _log_buffer_rate_limit(exc)
                return
            except Exception as exc:  # noqa: BLE001
                _log(f"  publish error {post_id}: {exc}")
                _record_publish_failure(post_id)
                return
            for r in results:
                if r.status == "posted":
                    _log(f"  PUBLISHED {r.post_id} - {r.event_title}")
                    _mark_published()
                elif r.status == "rate_limited":
                    _log_buffer_rate_limit_from_result(r.error)
                elif r.status == "skipped":
                    _log(f"  skipped {r.post_id}: {r.error}")
                else:
                    _log(f"  failed {r.post_id}: {r.error}")
                    _record_publish_failure(post_id.split("@")[0])
            return

    if not backlog:
        return

    approval_file, post = backlog[0]
    post_id = str(post.get("id", ""))
    _log(
        f"{approval_file.name}: preparing {post_id} for publish "
        f"(score {ap.score(post):.1f})."
    )

    if not _has_local_video(ap, post):
        if not _generate_one_post(approval_file, post):
            return
        media_issues = _validate_post_media(post_id, post)
        if media_issues:
            _log(
                f"  reject {post_id} after generate: {'; '.join(media_issues[:3])}"
            )
            _clear_post_media(approval_file, post_id, media_issues)
            return

    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    post = next((p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id), post)
    if not ap.get_video_url(post):
        media_issues = _validate_post_media(post_id, post)
        if media_issues:
            _log(
                f"  reject {post_id} before upload: {'; '.join(media_issues[:3])}"
            )
            _clear_post_media(approval_file, post_id, media_issues)
            return
        _log(f"  uploading {post_id}...")
        _run_upload(approval_file)


def _auto_approve_recent(*, limit: int = 5) -> None:
    total = 0
    for approval_file in _approval_files()[:limit]:
        total += _auto_approve_file(approval_file)
    if total:
        _log(f"Auto-approved {total} post(s) across latest approval file(s).")


def _post_sort_key(item: tuple[Path, dict]) -> tuple:
    import approval as ap

    approval_file, post = item
    post_id = str(post.get("id", ""))
    return (
        min(_media_reject_count(post_id), MAX_MEDIA_RETRIES),
        -ap.score(post),
        0 if ap.get_video_url(post) else 1,
        -approval_file.stat().st_mtime,
    )


def _published_story_fingerprints() -> set[str]:
    import approval as ap

    fingerprints: set[str] = set()
    for approval_file in _approval_files():
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        for post in payload.get("posts", []):
            if post.get("published") and not post.get("skip_reason"):
                fingerprints.add(ap.story_fingerprint(post))
    return fingerprints


def _mark_duplicate_skipped(approval_file: Path, post: dict, fingerprint: str) -> bool:
    """Mark a repost of an already-published story so the worker skips it."""

    post_id = str(post.get("id", ""))
    if post.get("published"):
        return False
    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    target = next(
        (p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id),
        None,
    )
    if not target or target.get("published"):
        return False
    title = str(target.get("event_title", post_id))[:60]
    target["published"] = True
    target["published_at"] = datetime.now(timezone.utc).isoformat()
    target["skip_reason"] = "duplicate_story"
    target["duplicate_of"] = fingerprint
    approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    _log(f"  skip duplicate story {post_id}: {title}")
    return True


def _pending_posts() -> list[tuple[Path, dict]]:
    """Approved + unpublished posts, highest opportunity score first."""

    import approval as ap

    published_fps = _published_story_fingerprints()
    pending: list[tuple[Path, dict]] = []
    for approval_file in _approval_files():
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        for post in payload.get("posts", []):
            if post.get("approved") and not post.get("published"):
                pending.append((approval_file, post))
    pending.sort(key=_post_sort_key)

    seen: set[str] = set()
    unique: list[tuple[Path, dict]] = []
    for approval_file, post in pending:
        fp = ap.story_fingerprint(post)
        if fp in published_fps:
            _mark_duplicate_skipped(approval_file, post, fp)
            continue
        if fp in seen:
            _mark_duplicate_skipped(approval_file, post, fp)
            continue
        seen.add(fp)
        unique.append((approval_file, post))
    return unique


def _validate_post_media(post_id: str, post: dict) -> list[str]:
    import story_media

    clips_path = Path("videos") / f"{post_id}.clips.json"
    return story_media.validate_post_clips(clips_path, post)


def _clear_post_media(approval_file: Path, post_id: str, issues: list[str]) -> None:
    import approval as ap

    for suffix in (".mp4", ".clips.json"):
        path = Path("videos") / f"{post_id}{suffix}"
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass

    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    target = next(
        (p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id),
        None,
    )
    if not target:
        return
    ap.set_video_url(target, "")
    ap.set_video_path(target, "")
    note = "; ".join(issues[:5])
    target["media_rejected_at"] = datetime.now(timezone.utc).isoformat()
    target["media_reject_reason"] = note
    approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    count = _record_media_reject(post_id)
    if count >= MAX_MEDIA_RETRIES:
        _log(f"  {post_id} failed media validation {count}x — deprioritized until fixed.")


def _media_reject_count(post_id: str) -> int:
    state = _load_state()
    return int(state.get("media_rejects", {}).get(post_id, 0) or 0)


def _record_media_reject(post_id: str) -> int:
    state = _load_state()
    rejects = dict(state.get("media_rejects", {}))
    rejects[post_id] = int(rejects.get(post_id, 0) or 0) + 1
    state["media_rejects"] = rejects
    _save_state(state)
    return rejects[post_id]


def _publish_failed_recently(post_id: str, *, window_sec: int = 3600) -> bool:
    state = _load_state()
    failures = state.get("publish_failures", {})
    last = float(failures.get(post_id, 0) or 0)
    return (time.time() - last) < window_sec


def _record_publish_failure(post_id: str) -> None:
    state = _load_state()
    failures = dict(state.get("publish_failures", {}))
    failures[post_id] = time.time()
    state["publish_failures"] = failures
    _save_state(state)


def _run_upload(approval_file: Path) -> None:
    import subprocess
    import sys

    timeout_sec = int(os.getenv("WORKER_UPLOAD_TIMEOUT_SEC", "600"))
    cmd = [
        sys.executable,
        "-m",
        "main",
        "upload",
        "--approval-file",
        str(approval_file),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=max(60, timeout_sec),
        )
    except subprocess.TimeoutExpired:
        _log(f"  upload timed out for {approval_file.name} after {timeout_sec}s")
        return
    output = (proc.stdout or proc.stderr or "").strip().splitlines()
    if output:
        _log(f"  {output[-1]}")
    if proc.returncode != 0:
        _log(f"  upload failed for {approval_file.name} (exit {proc.returncode})")


def _generate_one_post(approval_file: Path, post: dict) -> bool:
    import subprocess
    import sys

    post_id = str(post.get("id", ""))
    if _media_reject_count(post_id) >= MAX_MEDIA_RETRIES:
        _log(f"  skip generate {post_id}: media validation failed {MAX_MEDIA_RETRIES}x")
        return False
    timeout_sec = int(os.getenv("WORKER_GENERATE_TIMEOUT_SEC", "900"))
    _log(f"  generating video for {post_id} (timeout {timeout_sec}s)...")
    cmd = [
        sys.executable,
        str(Path(__file__).resolve().parent / "worker_generate.py"),
        str(approval_file),
        post_id,
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=max(120, timeout_sec),
        )
    except subprocess.TimeoutExpired:
        _log(f"  generate timed out for {post_id} after {timeout_sec}s")
        _record_media_reject(post_id)
        return False
    if proc.returncode != 0:
        err_text = (proc.stderr or proc.stdout or "").strip()
        err = err_text.splitlines()
        _log(f"  generate failed {post_id}: {err[-1] if err else proc.returncode}")
        if "MEDIA_INVALID" in err_text:
            _clear_post_media(approval_file, post_id, err[-1:] if err else ["generate failed"])
        return False
    output = (proc.stdout or "").strip().splitlines()
    _log(f"  generated {output[-1] if output else post_id}")
    return True


def _buffer_cooldown_remaining() -> float:
    import buffer

    until = buffer.buffer_rate_limited_until()
    remaining = max(0.0, until - time.time())
    if remaining <= 0:
        return 0.0
    state = _load_state()
    last_logged_until = float(state.get("buffer_limit_logged_until", 0) or 0)
    if until > last_logged_until:
        mins = int(remaining // 60)
        _log(f"Buffer rate limit active — skipping publish for ~{mins} min (24h API window).")
        state["buffer_limit_logged_until"] = until
        _save_state(state)
    return remaining


def _log_buffer_rate_limit(exc) -> None:
    import buffer

    retry = getattr(exc, "retry_after_sec", 0) or 3600
    until = buffer.record_buffer_rate_limit(retry, reason=str(exc))
    mins = int(max(0, until - time.time()) // 60)
    _log(f"Buffer rate limit hit — pausing publishes for ~{mins} min.")
    state = _load_state()
    state["buffer_limit_logged_until"] = until
    _save_state(state)


def _log_buffer_rate_limit_from_result(error: str) -> None:
    import buffer

    until = buffer.buffer_rate_limited_until()
    if until <= time.time():
        buffer.record_buffer_rate_limit(3600, reason=error)
        until = buffer.buffer_rate_limited_until()
    mins = int(max(0, until - time.time()) // 60)
    _log(f"Buffer rate limit hit — pausing publishes for ~{mins} min.")
    state = _load_state()
    state["buffer_limit_logged_until"] = until
    _save_state(state)


def _publish_interval_elapsed(interval_min: int) -> bool:
    state = _load_state()
    last = float(state.get("last_published_at", 0) or 0)
    if last <= 0:
        return True
    return (time.time() - last) >= interval_min * 60


def _mark_published() -> None:
    state = _load_state()
    state["last_published_at"] = time.time()
    _save_state(state)


def _load_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _has_local_video(ap_module, post: dict) -> bool:
    path = ap_module.get_video_path(post)
    return bool(path) and Path(path).exists()


def _approval_files() -> list[Path]:
    if not REPORTS_DIR.exists():
        return []
    return sorted(REPORTS_DIR.glob("*-buffer-approval-template.json"), key=lambda p: p.stat().st_mtime, reverse=True)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="World Soccer View continuous live worker.")
    parser.add_argument("--poll", type=int, default=int(os.getenv("WORKER_POLL_SEC", "60")))
    parser.add_argument("--scout-min", type=int, default=int(os.getenv("WORKER_SCOUT_MIN", "180")))
    parser.add_argument("--no-initial-scout", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_worker(args.poll, args.scout_min, not args.no_initial_scout))
