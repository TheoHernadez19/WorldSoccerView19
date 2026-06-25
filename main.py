"""World Soccer View daily viral content scouting automation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:
    # Type-checking only: avoids eagerly importing youtube (and requests) at runtime,
    # which would break the friendly "missing dependency" handling in main().
    from youtube import StorySource

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv() -> bool:
        return False


SEARCH_QUERIES = [
    (
        "FIFA World Cup soccer moments last 24 hours emotional underdog celebration mistake controversy",
        ["World Cup", "Emotional", "Underdog"],
    ),
    (
        "FIFA World Cup last 24 hours fight red card VAR mistake unusual moment celebration",
        ["World Cup", "Controversy", "Mistakes"],
    ),
    (
        "international soccer news last 24 hours viral moment emotional story controversy",
        ["International", "Viral"],
    ),
    (
        "Premier League transfer news controversy last 24 hours release clause shock move",
        ["Premier League", "Transfers"],
    ),
    (
        "Champions League soccer controversy transfer news last 24 hours viral",
        ["Champions League", "Transfers"],
    ),
    (
        "La Liga transfer controversy soccer viral news last 24 hours Real Madrid Barcelona",
        ["La Liga", "Transfers"],
    ),
    (
        "Bundesliga Serie A transfer controversy soccer news last 24 hours",
        ["Bundesliga", "Serie A", "Transfers"],
    ),
    (
        "MLS soccer viral moment celebration controversy transfer last 24 hours",
        ["MLS", "Viral"],
    ),
]

# Story scoring lives in scoring.py (World Cup-first keyword weights + team boosts).


def main() -> int:
    load_dotenv()
    parser = build_parser()
    argv = sys.argv[1:] or ["scout"]
    args = parser.parse_args(argv)

    try:
        from buffer import BufferError
    except ModuleNotFoundError:
        class BufferError(Exception):
            """Placeholder when Buffer dependencies are unavailable."""

    try:
        if args.command == "publish":
            return run_publish(args)
        if args.command == "profiles":
            return run_profiles()
        if args.command == "review":
            return run_review_command(args)
        if args.command == "generate":
            return run_generate(args)
        if args.command == "upload":
            return run_upload(args)
        if args.command == "music":
            return run_music(args)
        if args.command == "assets":
            return run_assets(args)
        if args.command == "dashboard":
            return run_dashboard(args)
        if args.command == "worker":
            return run_worker_command(args)
        if args.command == "monitor":
            return run_monitor_command(args)
        if args.command == "check-clips":
            return run_check_clips_command(args)
        if args.command == "write-scripts":
            return run_write_scripts_command(args)
        return run_scout(args)
    except ModuleNotFoundError as exc:
        if exc.name in {"requests", "dotenv"}:
            print(f"Missing dependency: {exc.name}. Run: pip install -r requirements.txt")
            return 1
        raise
    except BufferError as exc:
        print(f"Buffer error: {exc}")
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Find viral soccer stories, generate Shorts scripts, and save approval-ready posts.",
    )
    subparsers = parser.add_subparsers(dest="command")

    scout = subparsers.add_parser("scout", help="Run the daily content scouting automation")
    scout.add_argument("--max-results-per-query", type=int, default=int(os.getenv("MAX_RESULTS_PER_QUERY", "8")))
    scout.add_argument("--max-opportunities", type=int, default=int(os.getenv("MAX_OPPORTUNITIES", "8")))
    scout.add_argument("--output-dir", default=os.getenv("OUTPUT_DIR", "reports"))
    scout.add_argument("--raw-dir", default=os.getenv("RAW_DIR", "data/raw"))
    scout.add_argument("--run-id", default="")

    review = subparsers.add_parser("review", help="Interactively approve/reject posts in an approval file")
    review.add_argument("--approval-file", default="", help="Approval JSON file (defaults to the latest in reports/)")

    generate = subparsers.add_parser("generate", help="Generate vertical videos for approved posts")
    generate.add_argument("--approval-file", default="", help="Approval JSON file (defaults to the latest in reports/)")
    generate.add_argument("--video-dir", default=os.getenv("VIDEO_DIR", "videos"))
    generate.add_argument("--all", action="store_true", help="Generate for every post, not only approved ones")
    generate.add_argument("--force", action="store_true", help="Regenerate even when a video file already exists")
    generate.add_argument("--repair", action="store_true", help="Rebuild hooks/scripts/captions from source summaries before generating")
    generate.add_argument("--preview", action="store_true", help="Render one viral-style sample video (Cape Verde vs Spain)")
    generate.add_argument(
        "--skip-clip-check",
        action="store_true",
        help="Disable clip relevance agent gate (not recommended)",
    )
    generate.add_argument(
        "--skip-script-agent",
        action="store_true",
        help="Disable script writer agent (not recommended)",
    )

    write_scripts = subparsers.add_parser(
        "write-scripts",
        help="Script agent: write exact spoken voiceover scripts for approval posts",
    )
    write_scripts.add_argument("--approval-file", default="", help="Approval JSON (defaults to latest)")
    write_scripts.add_argument("--post-id", default="", help="Single post id only")
    write_scripts.add_argument("--approved-only", action="store_true", help="Only approved posts")
    write_scripts.add_argument("--json", action="store_true", help="Print JSON results")

    upload = subparsers.add_parser("upload", help="Upload generated videos to GitHub Releases and set public video_url")
    upload.add_argument("--approval-file", default="", help="Approval JSON file (defaults to the latest in reports/)")
    upload.add_argument("--dry-run", action="store_true", help="Show what would be uploaded without uploading")
    upload.add_argument("--tag", default="", help="GitHub release tag to upload assets to (default: wsv-media)")

    publish = subparsers.add_parser("publish", help="Publish approved posts through Buffer (dry-run by default)")
    publish.add_argument("--approval-file", default="", help="Approval JSON file (defaults to the latest in reports/)")
    publish.add_argument("--dry-run", action="store_true", help="Show what would be posted without calling Buffer (default)")
    publish.add_argument(
        "--execute",
        action="store_true",
        help="Actually publish to Buffer. Without this flag, publish runs in dry-run mode.",
    )

    subparsers.add_parser("profiles", help="List connected Buffer channels (formerly profiles)")
    subparsers.add_parser("music", help="Show music folder status (tracks per category)")
    subparsers.add_parser("assets", help="Show media + music asset status")

    dashboard = subparsers.add_parser("dashboard", help="Open the web review dashboard (preview + 1-click approve)")
    dashboard.add_argument("--port", type=int, default=8770)
    dashboard.add_argument("--no-open", action="store_true", help="Do not auto-open the browser")

    worker = subparsers.add_parser("worker", help="Run continuously: scout + auto-process site-approved posts (live)")
    worker.add_argument("--poll", type=int, default=int(os.getenv("WORKER_POLL_SEC", "60")))
    worker.add_argument("--scout-min", type=int, default=int(os.getenv("WORKER_SCOUT_MIN", "180")))
    worker.add_argument("--no-initial-scout", action="store_true")

    monitor = subparsers.add_parser("monitor", help="Check worker/dashboard/generate health and approval backlog")
    monitor.add_argument("--poll", type=int, default=0, help="Loop every N seconds (0 = one shot)")
    monitor.add_argument("--json", action="store_true", help="Print JSON snapshot")
    monitor.add_argument("--expect-worker", action="store_true", help="Fail exit code when worker is down")
    monitor.add_argument("--expect-dashboard", action="store_true", help="Fail exit code when dashboard is down")
    monitor.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "8770")))

    check_clips = subparsers.add_parser(
        "check-clips",
        help="Clip relevance agent: verify each short has a story-specific video clip",
    )
    check_clips.add_argument("--approval-file", default="", help="Approval JSON (defaults to latest)")
    check_clips.add_argument("--post-id", default="", help="Check a single post id only")
    check_clips.add_argument("--full", action="store_true", help="Run full network media search (slow; default is cached only)")
    check_clips.add_argument("--json", action="store_true", help="Print JSON report")
    check_clips.add_argument("--assets-dir", default=os.getenv("ASSETS_DIR", "assets"))
    return parser


def run_scout(args: argparse.Namespace) -> int:
    from youtube import ContentGenerator, save_outputs

    run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M-utc")
    print(f"World Soccer View scouting run: {run_id}")

    stories = discover_stories(args.max_results_per_query)
    stories = rank_and_dedupe_stories(stories)
    if not stories:
        print("No stories found. Check network access or configure TAVILY_API_KEY.")
        return 1

    raw_path = save_raw_stories(stories, args.raw_dir, run_id)
    print(f"Saved {len(stories)} raw ranked stories to {raw_path}")

    generator = ContentGenerator()
    if generator._openai_scout_enabled():
        print(f"Content scout: OpenAI ({generator.model}, max {generator.max_output_tokens} output tokens)")
    else:
        print("Content scout: local templates (no OpenAI tokens — Marco writes scripts at generate time)")
    opportunities = generator.generate(stories, max_opportunities=args.max_opportunities)
    if not opportunities:
        print("No content opportunities generated.")
        return 1

    outputs = save_outputs(
        opportunities=opportunities,
        output_dir=args.output_dir,
        run_id=run_id,
        metadata={
            "source_story_count": len(stories),
            "search_provider": "tavily" if os.getenv("TAVILY_API_KEY") else "gdelt",
            "max_opportunities": args.max_opportunities,
        },
    )

    min_score = _review_min_score()
    reached = [item for item in opportunities if item.opportunity_score >= min_score]

    print("Generated content opportunities:")
    for idx, item in enumerate(opportunities, 1):
        flag = "REACHES YOU" if item.opportunity_score >= min_score else "below threshold"
        print(f"{idx}. {item.event_title} ({item.opportunity_score}/10) - {item.posting_recommendation} [{flag}]")

    print(f"\n{len(reached)}/{len(opportunities)} stories scored >= {min_score} and reached your review queue.")
    if not reached:
        print("Nothing cleared the threshold. Lower REVIEW_MIN_SCORE in .env to see more.")

    print("\nSaved files:")
    for label, path in outputs.items():
        print(f"- {label}: {path}")

    report_path = outputs.get("markdown")
    if report_path is not None:
        print(f"\nReport: {report_path}")
    return 0


def _review_min_score() -> float:
    try:
        return float(os.getenv("REVIEW_MIN_SCORE", "8.0"))
    except (TypeError, ValueError):
        return 8.0


def run_publish(args: argparse.Namespace) -> int:
    from buffer import publish_approved_posts

    approval_file = _resolve_approval_file(getattr(args, "approval_file", ""))
    if approval_file is None:
        return 1

    dry_run = not getattr(args, "execute", False)
    mode = "DRY-RUN" if dry_run else "LIVE"
    print(f"Publish mode: {mode}  ({approval_file})")
    if dry_run:
        print("No posts will be sent. Re-run with --execute to publish for real.\n")

    results = publish_approved_posts(approval_file, dry_run=dry_run)
    if not results:
        print("No approved posts found in approval file.")
        return 0

    for result in results:
        if result.status == "failed":
            print(f"FAILED {result.post_id} {result.event_title}: {result.error}")
        elif result.status == "skipped":
            print(f"SKIPPED {result.post_id} {result.event_title}: {result.error}")
        else:
            print(f"{result.status.upper()} {result.post_id} {result.event_title}")
            if dry_run and result.response:
                print(json.dumps(result.response, indent=2))

    return 1 if any(result.status == "failed" for result in results) else 0


def run_review_command(args: argparse.Namespace) -> int:
    from review_queue import run_review

    approval_file = _resolve_approval_file(getattr(args, "approval_file", ""))
    if approval_file is None:
        return 1
    return run_review(approval_file)


def run_generate(args: argparse.Namespace) -> int:
    import json as _json

    import approval as ap
    from video_generator import (
        VideoDependencyError,
        VideoMetadataError,
        dependencies_available,
        generate_video,
    )

    try:
        from agents.clip_agent import ClipRelevanceError
    except ModuleNotFoundError:
        class ClipRelevanceError(Exception):
            """Placeholder when agents package is unavailable."""

    try:
        from agents.script_agent import ScriptError
    except ModuleNotFoundError:
        class ScriptError(Exception):
            """Placeholder when agents package is unavailable."""

    video_dir = Path(getattr(args, "video_dir", "videos"))

    if not dependencies_available():
        from video_generator import INSTALL_HINT

        print("Cannot generate videos yet.\n")
        print(INSTALL_HINT)
        return 1

    if getattr(args, "preview", False):
        return _run_preview(video_dir)

    approval_file = _resolve_approval_file(getattr(args, "approval_file", ""))
    if approval_file is None:
        return 1

    path = Path(approval_file)
    if getattr(args, "repair", False):
        from youtube import repair_approval_file

        count = repair_approval_file(path)
        print(f"Repaired public content for {count} post(s) in {path.name}.")

    payload = _json.loads(path.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if not isinstance(posts, list) or not posts:
        print("No posts found in approval file.")
        return 0

    targets = posts if getattr(args, "all", False) else [p for p in posts if bool(p.get("approved"))]
    if not targets:
        print("No approved posts to generate. Approve some first with: python3 main.py review")
        return 0

    run_id = str(payload.get("run_id") or path.name.split("-buffer-approval")[0])
    generated = 0

    force = bool(getattr(args, "force", False))
    for index, post in enumerate(targets, 1):
        existing = ap.get_video_path(post)
        if existing and Path(existing).exists() and not force:
            print(f"Skipping {post.get('id')} (video already exists): {existing}")
            continue

        spec = ap.post_to_video_spec(post)
        post_id = str(post.get("id") or f"{run_id}-{index:02d}")
        output = video_dir / f"{post_id}.mp4"
        try:
            if not getattr(args, "skip_script_agent", False) and _script_agent_enabled():
                from agents.script_agent import Marco

                Marco().write_post_script(post)
                spec = ap.post_to_video_spec(post)
            result = generate_video(
                spec,
                output,
                skip_clip_check=bool(getattr(args, "skip_clip_check", False)),
                skip_script_agent=bool(getattr(args, "skip_script_agent", False)),
                post=post,
            )
            ap.set_video_path(post, str(result.output))
            generated += 1
            print(f"Generated {result.output}  (metadata check: {result.metadata_check})")
        except ClipRelevanceError as exc:
            print(f"BLOCKED {post_id}: {exc}")
        except ScriptError as exc:
            print(f"BLOCKED {post_id}: {exc}")
        except VideoMetadataError as exc:
            print(f"BLOCKED {post_id}: {exc}")
        except VideoDependencyError as exc:
            print(f"Video generation unavailable: {exc}")
            break
        except Exception as exc:  # noqa: BLE001 - never crash the pipeline.
            print(f"Failed to generate video for {post_id}: {exc}")

    path.write_text(_json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    print(f"\nGenerated {generated} video(s). Updated {path}.")
    if generated:
        print(
            "Note: Buffer needs a PUBLIC video URL. Run: python3 main.py upload, "
            "then: python3 main.py publish --dry-run"
        )
    return 0


def _run_preview(video_dir: Path) -> int:
    from video_generator import VideoMetadataError, cape_verde_sample, generate_video

    spec = cape_verde_sample()
    run_id = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M%S-utc")
    output = video_dir / f"preview-{run_id}.mp4"
    print("Generating preview (Cape Verde vs Spain sample, no publishing)...\n")
    try:
        result = generate_video(spec, output)
    except VideoMetadataError as exc:
        print(f"BLOCKED: {exc}")
        return 1

    print("Preview generated.")
    print(f"  video path        : {result.output}")
    print(f"  subtitles         : {result.srt}")
    print(f"  scenes            : {result.scenes}")
    print(f"  internal metadata : blocked from video (check {result.metadata_check})")
    print(f"  voiceover         : {'yes' if result.voice_used else 'no'}")
    print(f"  background music   : {'yes' if result.music_used else 'no'}")
    print("  assets used       :")
    for asset in result.assets_used:
        print(f"    - {asset}")
    return 0


def run_upload(args: argparse.Namespace) -> int:
    from uploader import UploadError, upload_videos

    approval_file = _resolve_approval_file(getattr(args, "approval_file", ""))
    if approval_file is None:
        return 1

    dry_run = bool(getattr(args, "dry_run", False))
    tag = getattr(args, "tag", "") or None
    mode = "DRY-RUN" if dry_run else "UPLOAD"
    print(f"Upload mode: {mode}  ({approval_file})")
    if dry_run:
        print("No files will be uploaded and the approval file will not change.\n")

    try:
        results = upload_videos(approval_file, dry_run=dry_run, tag=tag)
    except UploadError as exc:
        print(f"Upload error: {exc}")
        return 1

    if not results:
        print("No local videos to upload. Generate videos first: python3 main.py generate")
        return 0

    for result in results:
        if result.status == "failed":
            print(f"FAILED {result.post_id} ({result.video_path}): {result.error}")
        elif result.status == "dry_run":
            print(f"WOULD UPLOAD {result.post_id}: {result.video_path}\n  -> {result.video_url}")
        else:
            print(f"UPLOADED {result.post_id}: {result.video_url}")

    if not dry_run and any(r.status == "uploaded" for r in results):
        print("\nvideo_url values written to the approval file.")
        print("Next: python3 main.py publish --dry-run   then   python3 main.py publish --execute")
    return 1 if any(r.status == "failed" for r in results) else 0


def _resolve_approval_file(approval_file: str) -> str | None:
    if approval_file:
        if Path(approval_file).exists():
            return approval_file
        print(f"Approval file not found: {approval_file}")
        return None

    latest = _latest_approval_file()
    if latest is None:
        print("No approval file found in reports/. Run: python3 main.py scout")
        return None
    print(f"Using latest approval file: {latest}")
    return str(latest)


def _latest_approval_file(reports_dir: str | Path = "reports") -> Path | None:
    directory = Path(reports_dir)
    if not directory.exists():
        return None
    candidates = sorted(
        directory.glob("*-buffer-approval-template.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def run_profiles() -> int:
    from buffer import BufferClient

    client = BufferClient()
    channels = client.channels()
    for channel in channels:
        print(
            json.dumps(
                {
                    "id": channel.get("id"),
                    "service": channel.get("service"),
                    "name": channel.get("name"),
                    "is_queue_paused": channel.get("isQueuePaused"),
                },
                indent=2,
            )
        )
    return 0


def run_dashboard(args: argparse.Namespace) -> int:
    import review_server

    return review_server.serve(
        port=int(getattr(args, "port", 8770)),
        open_browser=not getattr(args, "no_open", False),
    )


def _script_agent_enabled() -> bool:
    import os

    return os.getenv("SCRIPT_AGENT_ENFORCE", "1").strip().lower() not in {"0", "false", "no", "off"}


def run_write_scripts_command(args: argparse.Namespace) -> int:
    from agents.script_agent import Marco, print_scripts_report

    agent = Marco()
    approval_file = getattr(args, "approval_file", "") or ""
    post_id = getattr(args, "post_id", "") or ""

    if post_id:
        path = Path(approval_file) if approval_file else _latest_approval_file()
        if not path or not path.exists():
            print("No approval file found.")
            return 1
        payload = json.loads(path.read_text(encoding="utf-8"))
        posts = [p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id]
        if not posts:
            print(f"Post not found: {post_id}")
            return 1
    else:
        path = Path(approval_file) if approval_file else _latest_approval_file()
        if not path or not path.exists():
            print("No approval file found in reports/.")
            return 1
        payload = json.loads(path.read_text(encoding="utf-8"))
        posts = payload.get("posts", [])
        if getattr(args, "approved_only", False):
            posts = [p for p in posts if p.get("approved")]

    results = [agent.write_post_script(post) for post in posts]
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")

    if getattr(args, "json", False):
        print(json.dumps([r.to_dict() for r in results], indent=2, ensure_ascii=True))
    else:
        print_scripts_report(results)
        print(f"\nUpdated {path.name} with {len(results)} spoken script(s).")
    return 0 if all(r.passed for r in results) else 1


def run_check_clips_command(args: argparse.Namespace) -> int:
    from agents.clip_agent import Reel, print_report

    agent = Reel(assets_dir=getattr(args, "assets_dir", "assets"))
    fast = not getattr(args, "full", False)

    approval_file = getattr(args, "approval_file", "") or ""
    post_id = getattr(args, "post_id", "") or ""

    if post_id:
        import approval as ap

        path = Path(approval_file) if approval_file else _latest_approval_file()
        if not path or not path.exists():
            print("No approval file found.")
            return 1
        payload = json.loads(path.read_text(encoding="utf-8"))
        posts = [p for p in payload.get("posts", []) if str(p.get("id", "")) == post_id]
        if not posts:
            print(f"Post not found: {post_id}")
            return 1
        report = agent.check_posts(posts, fast=fast)
    elif approval_file:
        report = agent.check_approval_file(approval_file, fast=fast)
    else:
        path = _latest_approval_file()
        if not path:
            print("No approval file found in reports/.")
            return 1
        report = agent.check_approval_file(path, fast=fast)

    print_report(report, json_mode=getattr(args, "json", False))
    return report.exit_code()


def _latest_approval_file() -> Path | None:
    reports = Path("reports")
    if not reports.exists():
        return None
    files = sorted(reports.glob("*-buffer-approval-template.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def run_monitor_command(args: argparse.Namespace) -> int:
    import monitor as mon

    if args.poll > 0:
        return mon.run_monitor_loop(
            args.poll,
            expect_worker=args.expect_worker,
            expect_dashboard=args.expect_dashboard,
            dashboard_port=args.port,
            stale_generate_min=int(os.getenv("MONITOR_STALE_GENERATE_MIN", "45")),
            stale_worker_min=int(os.getenv("MONITOR_STALE_WORKER_MIN", "30")),
        )
    snapshot = mon.run_monitor(
        expect_worker=args.expect_worker,
        expect_dashboard=args.expect_dashboard,
        dashboard_port=args.port,
        stale_generate_min=int(os.getenv("MONITOR_STALE_GENERATE_MIN", "45")),
        stale_worker_min=int(os.getenv("MONITOR_STALE_WORKER_MIN", "30")),
    )
    mon._emit_snapshot(snapshot, json_mode=args.json)
    return snapshot.exit_code()


def run_worker_command(args: argparse.Namespace) -> int:
    import worker

    return worker.run_worker(
        poll_sec=int(getattr(args, "poll", 60)),
        scout_min=int(getattr(args, "scout_min", 180)),
        initial_scout=not getattr(args, "no_initial_scout", False),
    )


def run_music(args: argparse.Namespace) -> int:
    import music

    status = music.folder_status()
    total = sum(status.values())
    print("World Soccer View music library (assets/music/)")
    print("-" * 48)
    for category, count in status.items():
        marker = "  (EMPTY - add tracks)" if count == 0 else ""
        print(f"  {category:<14} {count} track(s){marker}")
    print("-" * 48)
    print(f"Total tracks      : {total}")
    print(f"Supported types   : {', '.join(music.SUPPORTED_EXTS)}")
    print(f"MUSIC_VOLUME      : {music.music_volume()}  (voice stays at 100%)")
    empty = [c for c, n in status.items() if n == 0]
    if empty:
        print(f"\nEmpty folders     : {', '.join(empty)}")
        print("Drop royalty-free football-edit tracks (phonk/trap) into those folders.")
    if total == 0:
        print("\nNote: with no tracks, videos generate WITHOUT music (voice + footage only).")
    return 0


def run_assets(args: argparse.Namespace) -> int:
    import music
    from video_generator import _list_assets, _list_images, dependencies_available

    assets_dir = Path("assets")
    clips, _ = _list_assets(assets_dir)
    images = _list_images(assets_dir)
    archive_clips: list = []
    try:
        import archive_fetcher

        archive_clips = archive_fetcher.list_cached_clips(assets_dir)
    except Exception:  # noqa: BLE001
        pass

    print("World Soccer View assets")
    print("-" * 48)
    print(f"  Video b-roll (assets/clips/)   : {len(clips)} file(s)")
    print(f"  Archive clips (assets/archive/): {len(archive_clips)} file(s)")
    print(f"  Photos (assets/images/)        : {len(images)} file(s)")
    print("  Music (assets/music/):")
    for category, count in music.folder_status(assets_dir).items():
        marker = "  (empty)" if count == 0 else ""
        print(f"    - {category:<14} {count} track(s){marker}")
    print("-" * 48)
    print("Capabilities:")
    print(f"  video deps (pillow+ffmpeg) : {'yes' if dependencies_available() else 'no (pip install -r requirements-video.txt)'}")
    print(f"  ElevenLabs voice key       : {'set' if os.getenv('ELEVENLABS_API_KEY') else 'not set (uses macOS say)'}")
    print(f"  Getty Images API           : {'set' if os.getenv('GETTY_API_KEY') and os.getenv('GETTY_API_SECRET') else 'not set (editorial clips need Getty subscription)'}")
    print(f"  Wikimedia Commons          : enabled (no key needed)")
    print(f"  Internet Archive           : enabled (no key needed; clips in assets/archive/)")
    print(f"  Pexels b-roll key          : {'set (not used by default)' if os.getenv('PEXELS_API_KEY') else 'not set'}")
    print(f"  MUSIC_VOLUME               : {music.music_volume()}")
    return 0


def discover_stories(max_results_per_query: int) -> list[StorySource]:
    import requests

    if os.getenv("TAVILY_API_KEY"):
        try:
            return search_with_tavily(max_results_per_query)
        except requests.exceptions.HTTPError as exc:
            if _is_rate_limited(exc):
                print("Tavily returned 429 Too Many Requests. Falling back to free sources.")
                return discover_fallback_stories(max_results_per_query)
            raise

    try:
        return search_with_gdelt(max_results_per_query)
    except requests.exceptions.HTTPError as exc:
        if _is_rate_limited(exc):
            print("GDELT returned 429 Too Many Requests. Falling back to RSS/sample stories.")
            return discover_fallback_stories(max_results_per_query)
        raise


def _is_rate_limited(exc: Exception) -> bool:
    """Return True when an HTTPError represents a 429 Too Many Requests response."""

    response = getattr(exc, "response", None)
    return response is not None and getattr(response, "status_code", None) == 429


def discover_fallback_stories(max_results_per_query: int) -> list[StorySource]:
    """No-key fallback used when primary providers are rate limited.

    Tries free public RSS feeds first, then a built-in set of sample soccer
    stories so the run still produces a report without any paid API.
    """

    stories = search_with_rss(max_results_per_query)
    if stories:
        return stories

    print("RSS feeds unavailable. Using built-in sample soccer stories.")
    return sample_soccer_stories()


def search_with_rss(max_results_per_query: int) -> list[StorySource]:
    """Pull recent soccer headlines from free, no-key RSS feeds."""

    import requests
    from xml.etree import ElementTree
    from youtube import StorySource

    feeds = [
        ("https://feeds.bbci.co.uk/sport/football/rss.xml", ["Football", "International"]),
        ("https://www.skysports.com/rss/12040", ["Football", "Transfers"]),
        ("https://www.espn.com/espn/rss/soccer/news", ["Soccer", "International"]),
    ]

    stories: list[StorySource] = []
    for feed_url, tags in feeds:
        try:
            response = requests.get(
                feed_url,
                timeout=30,
                headers={"User-Agent": "WorldSoccerView/1.0 (+https://worldsoccerview.example)"},
            )
            response.raise_for_status()
            root = ElementTree.fromstring(response.content)
        except Exception as exc:  # noqa: BLE001 - any feed failure should be skipped gracefully.
            print(f"Skipping RSS feed {feed_url}: {exc}")
            continue

        added = 0
        for item in root.iter("item"):
            if added >= max_results_per_query:
                break
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            if not title or not link:
                continue
            stories.append(
                StorySource(
                    title=title,
                    url=link,
                    source=_domain(link),
                    published_at=(item.findtext("pubDate") or "").strip(),
                    summary=(item.findtext("description") or "").strip(),
                    query="rss-fallback",
                    tags=list(tags),
                )
            )
            added += 1

    return stories


def sample_soccer_stories() -> list[StorySource]:
    """Built-in offline sample stories so a report can always be produced."""

    from youtube import StorySource

    samples = [
        (
            "World Cup underdog stuns favorites with late winner",
            "https://example.com/world-cup-underdog-late-winner",
            "A World Cup underdog scored a dramatic late winner, sparking emotional celebrations and a viral upset moment.",
            ["World Cup", "Underdog", "Emotional"],
        ),
        (
            "Controversial VAR decision overturns goal in Champions League clash",
            "https://example.com/champions-league-var-controversy",
            "A late VAR review overturned a goal in a Champions League match, igniting controversy and heated fan debate.",
            ["Champions League", "Controversy", "VAR"],
        ),
        (
            "Premier League shock transfer as star activates release clause",
            "https://example.com/premier-league-release-clause-transfer",
            "A Premier League star reportedly triggered a release clause, setting up a shock transfer move and major fan reaction.",
            ["Premier League", "Transfers"],
        ),
        (
            "Goalkeeper howler gifts opponents an own-goal style winner",
            "https://example.com/goalkeeper-mistake-winner",
            "A goalkeeper mistake led to a decisive goal, becoming an instant talking point and highlight-reel moment.",
            ["Mistakes", "Viral"],
        ),
        (
            "Emotional retirement tribute brings players to tears",
            "https://example.com/emotional-retirement-tribute",
            "A beloved player received an emotional tribute, with teammates and fans in tears during a heartfelt send-off.",
            ["Emotional", "International"],
        ),
        (
            "La Liga clash erupts after red card and touchline fight",
            "https://example.com/la-liga-red-card-fight",
            "A La Liga match boiled over with a red card and a touchline confrontation, fueling controversy and viral clips.",
            ["La Liga", "Controversy", "Mistakes"],
        ),
        (
            "MLS wonder goal celebration goes viral overnight",
            "https://example.com/mls-wonder-goal-celebration",
            "An MLS wonder goal and creative celebration went viral, drawing millions of views and global attention.",
            ["MLS", "Viral", "Celebration"],
        ),
        (
            "Bundesliga and Serie A linked in surprise transfer saga",
            "https://example.com/bundesliga-serie-a-transfer-saga",
            "A surprise transfer saga linking Bundesliga and Serie A clubs developed quickly, sparking speculation and debate.",
            ["Bundesliga", "Serie A", "Transfers"],
        ),
    ]

    return [
        StorySource(
            title=title,
            url=url,
            source=_domain(url),
            published_at=datetime.now(timezone.utc).isoformat(),
            summary=summary,
            query="sample-fallback",
            tags=list(tags),
        )
        for title, url, summary, tags in samples
    ]


def search_with_tavily(max_results_per_query: int) -> list[StorySource]:
    import requests
    from youtube import StorySource

    api_key = os.environ["TAVILY_API_KEY"]
    stories: list[StorySource] = []
    for query, tags in SEARCH_QUERIES:
        response = requests.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": f"{query}. Published in the last 24 hours.",
                "search_depth": "advanced",
                "max_results": max_results_per_query,
                "include_answer": False,
                "include_raw_content": False,
            },
            timeout=45,
        )
        response.raise_for_status()
        payload = response.json()
        for item in payload.get("results", []):
            stories.append(
                StorySource(
                    title=str(item.get("title", "")).strip(),
                    url=str(item.get("url", "")).strip(),
                    source=_domain(str(item.get("url", ""))),
                    published_at=str(item.get("published_date", "")),
                    summary=str(item.get("content", "")).strip(),
                    query=query,
                    tags=list(tags),
                )
            )
    return stories


def search_with_gdelt(max_results_per_query: int) -> list[StorySource]:
    """Use GDELT as a no-key fallback for recent news discovery."""

    import requests
    from youtube import StorySource

    stories: list[StorySource] = []
    for query, tags in SEARCH_QUERIES:
        gdelt_query = _gdelt_query(query)
        response = requests.get(
            "https://api.gdeltproject.org/api/v2/doc/doc",
            params={
                "query": gdelt_query,
                "mode": "artlist",
                "format": "json",
                "timespan": "1d",
                "maxrecords": max_results_per_query,
                "sort": "hybridrel",
            },
            timeout=45,
        )
        response.raise_for_status()
        payload = response.json()
        for item in payload.get("articles", []):
            stories.append(
                StorySource(
                    title=str(item.get("title", "")).strip(),
                    url=str(item.get("url", "")).strip(),
                    source=str(item.get("sourceCommonName", "")) or _domain(str(item.get("url", ""))),
                    published_at=str(item.get("seendate", "")),
                    summary=str(item.get("seendate", "")) + " " + str(item.get("domain", "")),
                    query=query,
                    tags=list(tags),
                )
            )
    return stories


def rank_and_dedupe_stories(stories: list[StorySource]) -> list[StorySource]:
    from scoring import is_excluded_sport

    seen: set[str] = set()
    ranked: list[StorySource] = []
    excluded = 0
    for story in stories:
        if not story.title or not story.url:
            continue
        if is_excluded_sport(story.title, story.summary, story.tags):
            excluded += 1
            continue
        key = _story_key(story)
        if key in seen:
            continue
        seen.add(key)
        story.score_hint = score_story(story)
        ranked.append(story)
    if excluded:
        print(f"Filtered out {excluded} non-soccer (e.g. cricket) stories.")
    ranked.sort(key=lambda story: story.score_hint, reverse=True)
    return ranked


def score_story(story: StorySource) -> float:
    from scoring import score_story as _score_story

    return _score_story(story)


def save_raw_stories(stories: list[StorySource], raw_dir: str | Path, run_id: str) -> Path:
    path = Path(raw_dir)
    path.mkdir(parents=True, exist_ok=True)
    output = path / f"{run_id}-ranked-source-stories.json"
    output.write_text(
        json.dumps([asdict(story) for story in stories], indent=2, ensure_ascii=True),
        encoding="utf-8",
    )
    return output


def _story_key(story: StorySource) -> str:
    normalized_url = re.sub(r"[?#].*$", "", story.url).rstrip("/")
    if normalized_url:
        return normalized_url
    raw = re.sub(r"\W+", "", story.title.lower())
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _domain(url: str) -> str:
    try:
        return urlparse(url).netloc.replace("www.", "")
    except Exception:  # noqa: BLE001 - defensive URL parsing.
        return ""


def _gdelt_query(query: str) -> str:
    # Keep the fallback broad enough for GDELT syntax while preserving soccer focus.
    words = [
        word
        for word in re.findall(r"[A-Za-z0-9]+", query.lower())
        if word
        not in {
            "last",
            "hours",
            "hour",
            "viral",
            "moment",
            "moments",
            "news",
            "story",
            "stories",
        }
    ]
    required = "(soccer OR football)"
    useful = " OR ".join(sorted(set(words[:10])))
    return f"{required} ({useful})" if useful else required


if __name__ == "__main__":
    raise SystemExit(main())
