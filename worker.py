"""Continuous live worker for World Soccer View (manual-approval mode).

Runs forever. On a loop it:
  1. Periodically scouts new stories (builds approval queues).
  2. For every post YOU approved on the dashboard (and not yet published):
     generates the video (if missing) -> uploads to a public URL (if missing)
     -> publishes LIVE through Buffer, then marks it published so it never reposts.

It NEVER auto-approves - approval happens only through the site
(`python3 main.py dashboard`). Stop with Ctrl+C.

Intervals (env):
  WORKER_POLL_SEC        seconds between cycles (default 60)
  WORKER_SCOUT_MIN       minutes between scouts (default 180; 0 disables scouting)
"""

from __future__ import annotations

import argparse
import json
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


def run_worker(poll_sec: int, scout_min: int, initial_scout: bool) -> int:
    load_dotenv()
    _log(f"Worker started. poll={poll_sec}s scout={scout_min}min "
         f"(manual approval via dashboard; auto-approve OFF).")
    last_scout = 0.0
    if not initial_scout:
        last_scout = time.time()

    try:
        while True:
            now = time.time()
            try:
                if scout_min > 0 and (now - last_scout) >= scout_min * 60:
                    _scout()
                    last_scout = now
                _process_all()
            except Exception as exc:  # noqa: BLE001 - keep the loop alive.
                _log(f"Cycle error: {exc}")
            time.sleep(max(5, poll_sec))
    except KeyboardInterrupt:
        _log("Worker stopped.")
    return 0


def _scout() -> None:
    import main

    _log("Scouting new stories...")
    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M-utc")
    import os

    ns = argparse.Namespace(
        max_results_per_query=int(os.getenv("MAX_RESULTS_PER_QUERY", "8")),
        max_opportunities=int(os.getenv("MAX_OPPORTUNITIES", "8")),
        output_dir=os.getenv("OUTPUT_DIR", "reports"),
        raw_dir=os.getenv("RAW_DIR", "data/raw"),
        run_id=run_id,
    )
    code = main.run_scout(ns)
    _log(f"Scout finished (exit {code}). Review/approve in the dashboard.")


def _process_all() -> None:
    import approval as ap
    import buffer
    import main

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

        # 3) Publish each approved + unpublished post that now has a public URL.
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        targets = [p for p in payload.get("posts", []) if p.get("approved") and not p.get("published")]
        for post in targets:
            post_id = str(post.get("id", ""))
            if not ap.get_video_url(post):
                _log(f"  skip {post_id}: no public video_url yet.")
                continue
            try:
                results = buffer.publish_post(str(approval_file), post_id, dry_run=False)
            except Exception as exc:  # noqa: BLE001
                _log(f"  publish error {post_id}: {exc}")
                continue
            for r in results:
                if r.status == "posted":
                    _log(f"  PUBLISHED {r.post_id} - {r.event_title}")
                elif r.status == "skipped":
                    _log(f"  skipped {r.post_id}: {r.error}")
                else:
                    _log(f"  failed {r.post_id}: {r.error}")


def _has_local_video(ap_module, post: dict) -> bool:
    path = ap_module.get_video_path(post)
    return bool(path) and Path(path).exists()


def _approval_files() -> list[Path]:
    if not REPORTS_DIR.exists():
        return []
    return sorted(REPORTS_DIR.glob("*-buffer-approval-template.json"), key=lambda p: p.stat().st_mtime, reverse=True)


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
    parser.add_argument("--poll", type=int, default=int(__import__("os").getenv("WORKER_POLL_SEC", "60")))
    parser.add_argument("--scout-min", type=int, default=int(__import__("os").getenv("WORKER_SCOUT_MIN", "180")))
    parser.add_argument("--no-initial-scout", action="store_true")
    args = parser.parse_args()
    raise SystemExit(run_worker(args.poll, args.scout_min, not args.no_initial_scout))
