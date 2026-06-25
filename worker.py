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
  WORKER_AUTO_APPROVE          auto-approve high-scoring posts after scout (default false)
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


def run_worker(poll_sec: int, scout_min: int, initial_scout: bool) -> int:
    load_dotenv()
    publish_min = int(os.getenv("WORKER_PUBLISH_INTERVAL_MIN", "60"))
    auto_approve = _env_bool("WORKER_AUTO_APPROVE", default=False)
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
    return 0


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
        if approval_files:
            count = _auto_approve_file(approval_files[0])
            _log(f"Auto-approved {count} post(s) in {approval_files[0].name}.")


def _auto_approve_file(approval_file: Path) -> int:
    import approval as ap

    threshold = float(os.getenv("AUTO_APPROVE_SCORE", "8.5"))
    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    approved = 0
    for post in posts:
        if post.get("published"):
            continue
        score = ap.score(post)
        risk = ap.copyright_risk(post)
        has_script = bool(str(ap.public_field(post, "script", "")).strip())
        eligible = score >= threshold and risk == "low" and has_script
        if eligible and not post.get("approved"):
            post["approved"] = True
            approved += 1
            _log(f"  auto-approved {post.get('id')} (score {score}, risk {risk})")
    if approved:
        approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return approved


def _process_all(*, publish_interval_min: int) -> None:
    import approval as ap
    import buffer
    import main

    if _buffer_cooldown_remaining() > 0:
        return

    published_this_cycle = False
    for approval_file in _approval_files():
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        posts = payload.get("posts", [])
        targets = [p for p in posts if p.get("approved") and not p.get("published")]
        if not targets:
            continue

        _log(f"{approval_file.name}: {len(targets)} approved + unpublished post(s).")

        # 1) Generate videos for approved posts that don't have one yet.
        if any(not _has_local_video(ap, p) for p in targets):
            _log("  generating videos...")
            main.run_generate(argparse.Namespace(
                approval_file=str(approval_file), video_dir="videos", all=False, preview=False))

        # 2) Upload to public URLs for approved posts missing one.
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        targets = [p for p in payload.get("posts", []) if p.get("approved") and not p.get("published")]
        if any(not ap.get_video_url(p) for p in targets):
            _log("  uploading to public URLs...")
            main.run_upload(argparse.Namespace(
                approval_file=str(approval_file), dry_run=False, tag=""))

        # 3) Publish one ready post per cycle when the hourly interval has elapsed.
        if publish_interval_min > 0 and not _publish_interval_elapsed(publish_interval_min):
            _log(f"  publish cooldown active ({publish_interval_min}min interval).")
            return

        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        targets = [p for p in payload.get("posts", []) if p.get("approved") and not p.get("published")]
        for post in targets:
            post_id = str(post.get("id", ""))
            if not ap.get_video_url(post):
                _log(f"  skip {post_id}: no public video_url yet.")
                continue
            try:
                results = buffer.publish_post(str(approval_file), post_id, dry_run=False)
            except buffer.BufferRateLimitError as exc:
                _log_buffer_rate_limit(exc)
                return
            except Exception as exc:  # noqa: BLE001
                _log(f"  publish error {post_id}: {exc}")
                continue
            for r in results:
                if r.status == "posted":
                    _log(f"  PUBLISHED {r.post_id} - {r.event_title}")
                    _mark_published()
                    published_this_cycle = True
                elif r.status == "rate_limited":
                    _log_buffer_rate_limit_from_result(r.error)
                    return
                elif r.status == "skipped":
                    _log(f"  skipped {r.post_id}: {r.error}")
                else:
                    _log(f"  failed {r.post_id}: {r.error}")
            if published_this_cycle:
                return
        return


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
