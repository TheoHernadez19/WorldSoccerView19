"""One-shot video generation for the live worker subprocess."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import approval as ap
import story_media
from video_generator import VideoDependencyError, VideoMetadataError, generate_video

ATTEMPTS = (
    {"fast_preview": False, "skip_clip_check": True, "label": "full media fetch"},
    {"fast_preview": False, "skip_clip_check": False, "label": "Reel full fetch"},
    {"fast_preview": True, "skip_clip_check": True, "label": "fast preview"},
)


def _cleanup_outputs(out: Path) -> None:
    for path in (out, out.with_suffix(".clips.json"), out.with_suffix(".srt")):
        if path.exists():
            path.unlink()


def main() -> int:
    approval_file = Path(sys.argv[1])
    post_id = sys.argv[2]
    payload = json.loads(approval_file.read_text(encoding="utf-8"))
    post = next(p for p in payload["posts"] if p["id"] == post_id)
    spec = ap.post_to_video_spec(post)
    out = Path("videos") / f"{post_id}.mp4"
    clips = out.with_suffix(".clips.json")
    issues: list[str] = []

    for attempt in ATTEMPTS:
        _cleanup_outputs(out)
        try:
            result = generate_video(
                spec,
                out,
                fast_preview=attempt["fast_preview"],
                skip_script_agent=True,
                skip_clip_check=attempt["skip_clip_check"],
                post=post,
            )
        except (VideoDependencyError, VideoMetadataError) as exc:
            print(f"{attempt['label']} failed: {exc}", file=sys.stderr)
            continue
        except Exception as exc:  # noqa: BLE001
            print(f"{attempt['label']} error: {exc}", file=sys.stderr)
            continue

        issues = story_media.validate_post_clips(clips, post)
        if not issues:
            target = next(p for p in payload["posts"] if p["id"] == post_id)
            ap.set_video_path(target, str(result.output))
            approval_file.write_text(
                json.dumps(payload, indent=2, ensure_ascii=True),
                encoding="utf-8",
            )
            print(result.output)
            return 0

        print(
            f"{attempt['label']} invalid: {'; '.join(issues[:3])}",
            file=sys.stderr,
        )

    print(f"MEDIA_INVALID: {'; '.join(issues[:5])}", file=sys.stderr)
    _cleanup_outputs(out)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
