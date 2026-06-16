"""Full daily pipeline for World Soccer View.

Manual mode (AUTO_PUBLISH=false, the default):
  Scouts stories and builds the approval queue, then stops and tells you how to
  review and dry-run publish. Nothing is ever published automatically.

Auto mode (AUTO_PUBLISH=true):
  Scouts stories, auto-approves only high-scoring low-copyright-risk stories that
  have a script, generates videos, then publishes through Buffer. Everything is
  logged. Posts still require a public video URL before Buffer will accept them.
"""

from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv() -> bool:
        return False


LOG_DIR = Path("data")


class Logger:
    """Tiny tee logger: prints to stdout and appends to a daily log file."""

    def __init__(self, run_id: str) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self.path = LOG_DIR / f"run-daily-{run_id}.log"
        self._handle = self.path.open("a", encoding="utf-8")

    def log(self, message: str = "") -> None:
        print(message)
        self._handle.write(message + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def main() -> int:
    load_dotenv()
    import main as cli

    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M-utc")
    auto_publish = _env_bool("AUTO_PUBLISH", default=False)
    auto_approve_score = _env_float("AUTO_APPROVE_SCORE", default=8.5)

    logger = Logger(run_id)
    try:
        logger.log(f"=== World Soccer View daily pipeline {run_id} ===")
        logger.log(f"AUTO_PUBLISH={auto_publish}  AUTO_APPROVE_SCORE={auto_approve_score}")
        logger.log("")

        logger.log("[1/4] Scouting stories...")
        scout_args = argparse.Namespace(
            max_results_per_query=int(os.getenv("MAX_RESULTS_PER_QUERY", "8")),
            max_opportunities=int(os.getenv("MAX_OPPORTUNITIES", "8")),
            output_dir=os.getenv("OUTPUT_DIR", "reports"),
            raw_dir=os.getenv("RAW_DIR", "data/raw"),
            run_id=run_id,
        )
        scout_code = cli.run_scout(scout_args)
        if scout_code != 0:
            logger.log("Scouting failed; stopping.")
            return scout_code

        approval_file = cli._latest_approval_file(scout_args.output_dir)
        if approval_file is None:
            logger.log("No approval file produced; stopping.")
            return 1
        logger.log(f"Approval queue: {approval_file}")
        logger.log("")

        if not auto_publish:
            logger.log("[manual mode] Stopping after building the approval queue.")
            logger.log("")
            logger.log("Review with:          python3 main.py review")
            logger.log("Dry-run publish with: python3 main.py publish --dry-run")
            return 0

        logger.log("[2/4] Auto-approving high-scoring, low-copyright-risk stories...")
        approved_count = _auto_approve(approval_file, auto_approve_score, logger)
        if approved_count == 0:
            logger.log("Nothing met the auto-approval bar. Stopping (nothing to publish).")
            return 0
        logger.log("")

        logger.log("[3/5] Generating videos for approved posts...")
        generate_args = argparse.Namespace(approval_file=str(approval_file), video_dir=os.getenv("VIDEO_DIR", "videos"), all=False)
        cli.run_generate(generate_args)
        logger.log("")

        logger.log("[4/5] Uploading videos to public URLs (GitHub Releases)...")
        try:
            upload_args = argparse.Namespace(approval_file=str(approval_file), dry_run=False, tag="")
            cli.run_upload(upload_args)
        except Exception as exc:  # noqa: BLE001 - uploading is best-effort in the pipeline.
            logger.log(f"  upload step skipped: {exc}")
        _finalize_auto_approval(approval_file, logger)
        logger.log("")

        logger.log("[5/5] Publishing through Buffer (live)...")
        publish_args = argparse.Namespace(approval_file=str(approval_file), dry_run=False, execute=True)
        publish_code = cli.run_publish(publish_args)
        logger.log("")
        logger.log(f"Pipeline complete. Log saved to {logger.path}")
        return publish_code
    finally:
        logger.close()


def _auto_approve(approval_file: Path, threshold: float, logger: Logger) -> int:
    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    approved = 0
    for post in posts:
        score = _as_float(post.get("score"))
        risk = str(post.get("copyright_risk", "")).strip().lower()
        has_script = bool(str(post.get("script", "")).strip())
        eligible = score >= threshold and risk == "low" and has_script
        post["approved"] = bool(eligible)
        if eligible:
            approved += 1
            logger.log(f"  approved {post.get('id')} (score {score}, risk {risk})")
    approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    logger.log(f"  auto-approved {approved}/{len(posts)} posts")
    return approved


def _finalize_auto_approval(approval_file: Path, logger: Logger) -> None:
    """Keep approval only when a video was generated or a public URL exists."""

    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    revoked = 0
    for post in posts:
        if not post.get("approved"):
            continue
        has_video = bool(str(post.get("video_url", "")).strip()) or bool(str(post.get("video_path", "")).strip())
        if not has_video:
            post["approved"] = False
            revoked += 1
            logger.log(f"  unapproved {post.get('id')} (no video generated or video_url)")
    approval_file.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    if revoked:
        logger.log(f"  revoked approval for {revoked} post(s) without video")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    return _as_float(os.getenv(name), default)


def _as_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


if __name__ == "__main__":
    raise SystemExit(main())
