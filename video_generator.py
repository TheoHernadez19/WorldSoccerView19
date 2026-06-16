"""Safe vertical short-form video generation for World Soccer View.

Generates clean, copyright-safe 9:16 videos from text only: a dark background,
a big headline, story bullet points, animated caption pages, and a channel
watermark. It never downloads or embeds copyrighted match footage.

Backends, in order of preference:
1. Pillow (frame rendering) + FFmpeg (encoding). FFmpeg is resolved from the
   system PATH or from the optional ``imageio-ffmpeg`` package.
2. MoviePy, if installed (it bundles its own FFmpeg).

If no usable backend is available, ``VideoDependencyError`` is raised with clear
install instructions. Callers should catch it and continue without crashing.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

WIDTH = 1080
HEIGHT = 1920
FPS = 24
MIN_DURATION = 30.0
MAX_DURATION = 45.0
WATERMARK = "World Soccer View"

BACKGROUND_COLOR = (11, 15, 20)
ACCENT_COLOR = (46, 204, 113)
HEADLINE_COLOR = (255, 255, 255)
BODY_COLOR = (210, 215, 222)
CAPTION_COLOR = (255, 255, 255)
CAPTION_HIGHLIGHT = (46, 204, 113)
WATERMARK_COLOR = (140, 150, 162)

INSTALL_HINT = (
    "Video generation needs Pillow plus an FFmpeg binary.\n"
    "  Recommended (no system install required):\n"
    "    pip install -r requirements-video.txt\n"
    "  Or install pieces manually:\n"
    "    pip install pillow imageio-ffmpeg\n"
    "  Or install a system FFmpeg (e.g. 'brew install ffmpeg' on macOS) and 'pip install pillow'.\n"
    "  MoviePy is also supported if installed: pip install moviepy"
)

FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/SFNS.ttf",
    "/Library/Fonts/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/arial.ttf",
]


class VideoDependencyError(RuntimeError):
    """Raised when no usable video backend is available."""


@dataclass
class VideoSpec:
    """Inputs for a generated short."""

    title: str
    hook: str = ""
    script: str = ""
    bullets: list[str] = field(default_factory=list)
    watermark: str = WATERMARK


def dependencies_available() -> bool:
    """Return True if at least one backend can render a video."""

    if _pillow_available() and _resolve_ffmpeg() is not None:
        return True
    return _moviepy_available()


def generate_video(spec: VideoSpec, output_path: str | Path) -> Path:
    """Render ``spec`` to a vertical MP4 at ``output_path``.

    Also writes a sidecar ``.srt`` with the caption pages next to the video.
    Raises ``VideoDependencyError`` if no backend is available.
    """

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)

    pages = _caption_pages(spec.script or spec.hook or spec.title)
    durations = _page_durations(pages)
    _write_srt(output.with_suffix(".srt"), pages, durations)

    if _pillow_available() and _resolve_ffmpeg() is not None:
        _render_with_pillow_ffmpeg(spec, pages, durations, output)
        return output

    if _moviepy_available():
        _render_with_moviepy(spec, pages, durations, output)
        return output

    raise VideoDependencyError(INSTALL_HINT)


# ---------------------------------------------------------------------------
# Backend availability helpers
# ---------------------------------------------------------------------------


def _pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ModuleNotFoundError:
        return False


def _moviepy_available() -> bool:
    try:
        import moviepy  # noqa: F401
        return True
    except ModuleNotFoundError:
        return False


def _resolve_ffmpeg() -> str | None:
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001 - optional dependency.
        return None


# ---------------------------------------------------------------------------
# Text layout helpers
# ---------------------------------------------------------------------------


def _caption_pages(script: str, words_per_page: int = 7) -> list[str]:
    words = (script or "").split()
    if not words:
        return [""]
    pages = [" ".join(words[i : i + words_per_page]) for i in range(0, len(words), words_per_page)]
    return pages or [""]


def _page_durations(pages: list[str]) -> list[float]:
    raw = [max(1.6, len(page.split()) / 2.2) for page in pages]
    total = sum(raw) or 1.0
    target = min(MAX_DURATION, max(MIN_DURATION, total))
    scale = target / total
    return [round(value * scale, 3) for value in raw]


def _wrap(text: str, width: int) -> list[str]:
    if not text:
        return []
    return textwrap.wrap(text, width=width) or [text]


# ---------------------------------------------------------------------------
# Pillow + FFmpeg backend
# ---------------------------------------------------------------------------


def _load_font(size: int):
    from PIL import ImageFont

    for path in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:  # noqa: BLE001 - try next candidate.
                continue
    return ImageFont.load_default()


def _draw_centered(draw, text: str, font, y: int, color, line_spacing: int = 12) -> int:
    width = draw.im.size[0] if hasattr(draw, "im") else WIDTH
    for line in text.split("\n"):
        bbox = draw.textbbox((0, 0), line, font=font)
        line_w = bbox[2] - bbox[0]
        line_h = bbox[3] - bbox[1]
        draw.text(((width - line_w) / 2, y), line, font=font, fill=color)
        y += line_h + line_spacing
    return y


def _render_page_image(spec: VideoSpec, caption: str, index: int, total: int):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND_COLOR)
    draw = ImageDraw.Draw(image)

    headline_font = _load_font(78)
    bullet_font = _load_font(46)
    caption_font = _load_font(58)
    watermark_font = _load_font(40)
    accent_font = _load_font(38)

    draw.rectangle([0, 0, WIDTH, 14], fill=ACCENT_COLOR)

    y = 150
    y = _draw_centered(draw, spec.watermark.upper(), accent_font, y, ACCENT_COLOR)
    y += 40

    headline = "\n".join(_wrap(spec.title, 18))
    y = _draw_centered(draw, headline, headline_font, y, HEADLINE_COLOR, line_spacing=18)
    y += 50

    for bullet in spec.bullets[:4]:
        bullet_text = "\n".join(_wrap(f"• {bullet}", 30))
        y = _draw_centered(draw, bullet_text, bullet_font, y, BODY_COLOR, line_spacing=10)
        y += 26

    caption_lines = _wrap(caption, 26)
    caption_block = "\n".join(caption_lines)
    caption_y = HEIGHT - 520
    color = CAPTION_HIGHLIGHT if index % 2 == 0 else CAPTION_COLOR
    _draw_centered(draw, caption_block, caption_font, caption_y, color, line_spacing=14)

    progress_w = int(WIDTH * (index + 1) / max(1, total))
    draw.rectangle([0, HEIGHT - 22, progress_w, HEIGHT], fill=ACCENT_COLOR)

    draw.text((40, HEIGHT - 90), spec.watermark, font=watermark_font, fill=WATERMARK_COLOR)
    return image


def _render_with_pillow_ffmpeg(
    spec: VideoSpec,
    pages: list[str],
    durations: list[float],
    output: Path,
) -> None:
    ffmpeg = _resolve_ffmpeg()
    if ffmpeg is None:
        raise VideoDependencyError(INSTALL_HINT)

    total = len(pages)
    with tempfile.TemporaryDirectory(prefix="wsv-video-") as tmpdir:
        tmp = Path(tmpdir)
        frame_paths: list[Path] = []
        for index, caption in enumerate(pages):
            image = _render_page_image(spec, caption, index, total)
            frame_path = tmp / f"frame_{index:04d}.png"
            image.save(frame_path)
            frame_paths.append(frame_path)

        concat_lines: list[str] = []
        for frame_path, duration in zip(frame_paths, durations):
            concat_lines.append(f"file '{frame_path.as_posix()}'")
            concat_lines.append(f"duration {duration}")
        concat_lines.append(f"file '{frame_paths[-1].as_posix()}'")
        concat_file = tmp / "frames.txt"
        concat_file.write_text("\n".join(concat_lines), encoding="utf-8")

        command = [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-f",
            "lavfi",
            "-i",
            "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-shortest",
            "-t",
            str(MAX_DURATION),
            "-vf",
            f"scale={WIDTH}:{HEIGHT},format=yuv420p",
            "-r",
            str(FPS),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(output),
        ]
        result = subprocess.run(command, capture_output=True, text=True)
        if result.returncode != 0:
            raise VideoDependencyError(
                "FFmpeg failed to encode the video.\n"
                f"{result.stderr.strip()[-800:]}\n\n{INSTALL_HINT}"
            )


# ---------------------------------------------------------------------------
# MoviePy backend (optional)
# ---------------------------------------------------------------------------


def _render_with_moviepy(
    spec: VideoSpec,
    pages: list[str],
    durations: list[float],
    output: Path,
) -> None:
    try:
        from moviepy import ColorClip, CompositeVideoClip, TextClip, concatenate_videoclips
    except Exception as exc:  # noqa: BLE001 - import shape varies across versions.
        raise VideoDependencyError(f"MoviePy import failed: {exc}\n\n{INSTALL_HINT}") from exc

    clips = []
    for caption, duration in zip(pages, durations):
        background = ColorClip(size=(WIDTH, HEIGHT), color=BACKGROUND_COLOR, duration=duration)
        layers = [background]
        try:
            headline = TextClip(
                text=spec.title,
                font_size=72,
                color="white",
                method="caption",
                size=(WIDTH - 160, None),
            ).with_duration(duration).with_position(("center", 320))
            layers.append(headline)
            if caption:
                cap = TextClip(
                    text=caption,
                    font_size=56,
                    color="white",
                    method="caption",
                    size=(WIDTH - 160, None),
                ).with_duration(duration).with_position(("center", HEIGHT - 520))
                layers.append(cap)
        except Exception:  # noqa: BLE001 - text rendering may need extra config.
            pass
        clips.append(CompositeVideoClip(layers, size=(WIDTH, HEIGHT)))

    video = concatenate_videoclips(clips, method="compose")
    video.write_videofile(str(output), fps=FPS, codec="libx264", audio=False, logger=None)


def _write_srt(path: Path, pages: list[str], durations: list[float]) -> None:
    def stamp(seconds: float) -> str:
        millis = int(round(seconds * 1000))
        hours, millis = divmod(millis, 3_600_000)
        minutes, millis = divmod(millis, 60_000)
        secs, millis = divmod(millis, 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"

    lines: list[str] = []
    cursor = 0.0
    for index, (page, duration) in enumerate(zip(pages, durations), 1):
        start = cursor
        end = cursor + duration
        cursor = end
        lines.append(str(index))
        lines.append(f"{stamp(start)} --> {stamp(end)}")
        lines.append(page or "")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
