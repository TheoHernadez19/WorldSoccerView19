"""Viral-style vertical short-form video generation for World Soccer View.

Produces a fast, story-driven 9:16 short (not a report): a dramatic hook in the
first ~2 seconds, voiceover narration, short synced captions, simple soccer
graphic cards (matchup / scoreline), background music ducked under the voice,
and a small watermark. It NEVER renders internal review metadata
(opportunity score, copyright risk, posting recommendation, source links, etc.).

Public vs. review separation:
- ``VideoSpec`` carries only PUBLIC content (hook, title, script, captions,
  teams/scoreline, hashtags). Review metadata never enters this module.
- ``sanitize_video_text`` strips any internal labels that slip into text.
- Before exporting, all on-screen text is validated; if review metadata is
  detected, generation fails with a clear message instead of leaking it.

Assets:
- Prefers background clips from ``assets/clips`` and music from ``assets/music``.
- Falls back to a cinematic dark background when no clips are available.

Backends: Pillow (frames) + FFmpeg (encode, from PATH or imageio-ffmpeg).
macOS ``say`` is used for voiceover when available (optional).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

WIDTH = 1080
HEIGHT = 1920
FPS = 24
MIN_DURATION = 30.0
MAX_DURATION = 45.0
HOOK_SECONDS = 2.0
ENDCARD_SECONDS = 1.6
WATERMARK = "World Soccer View"

BACKGROUND_TOP = (10, 16, 28)
BACKGROUND_BOTTOM = (4, 6, 10)
ACCENTS = [
    (46, 204, 113),
    (52, 152, 219),
    (241, 196, 15),
    (231, 76, 60),
    (155, 89, 182),
]
HOOK_COLOR = (255, 255, 255)
CAPTION_COLOR = (255, 255, 255)
WATERMARK_COLOR = (150, 160, 172)

INSTALL_HINT = (
    "Video generation needs Pillow plus an FFmpeg binary.\n"
    "  Recommended (no system install required):\n"
    "    pip install -r requirements-video.txt\n"
    "  Or: pip install pillow imageio-ffmpeg\n"
    "  Or install a system FFmpeg ('brew install ffmpeg') and 'pip install pillow'."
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

# Internal review labels that must never appear on screen.
_COLON_LABELS = [
    "Opportunity Score:", "Copyright Risk:", "Posting Recommendation:",
    "Source Links:", "What Happened:", "Why People Care:", "Viral Potential:",
    "Best Content Angle:", "Best Opportunity:",
]
_PLAIN_PHRASES = [
    "Opportunity Score", "Copyright Risk", "Posting Recommendation",
    "Source Links", "Best Content Angle", "Viral Potential",
    "What is your take?",
]
# Any of these appearing on screen blocks export entirely.
_BLOCKED_TERMS = ["opportunity score", "copyright risk", "posting recommendation"]


class VideoDependencyError(RuntimeError):
    """Raised when no usable video backend is available."""


class VideoMetadataError(RuntimeError):
    """Raised when internal review metadata would appear on screen."""


@dataclass
class VideoSpec:
    """PUBLIC content only. No review metadata belongs here."""

    hook: str
    title: str = ""
    script: str = ""
    captions: list[str] = field(default_factory=list)
    home_team: str = ""
    away_team: str = ""
    scoreline: str = ""
    watermark: str = WATERMARK
    hashtags: list[str] = field(default_factory=list)  # for Buffer, never rendered


@dataclass
class GenerationResult:
    output: Path
    srt: Path
    scenes: int
    voice_used: bool
    music_used: bool
    clip_used: bool
    assets_used: list[str]
    metadata_check: str = "passed"


def sanitize_video_text(text: str) -> str:
    """Strip internal review labels/phrases from any text bound for the screen."""

    if not text:
        return ""
    cleaned = text
    for label in _COLON_LABELS:
        cleaned = re.sub(re.escape(label) + r"[^\n]*", "", cleaned, flags=re.IGNORECASE)
    for phrase in _PLAIN_PHRASES:
        cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" -:\u2022\t\n")


def dependencies_available() -> bool:
    return _pillow_available() and _resolve_ffmpeg() is not None


def cape_verde_sample() -> VideoSpec:
    """Built-in preview sample (Cape Verde 0-0 Spain)."""

    return VideoSpec(
        hook="CAPE VERDE JUST SHOCKED THE WORLD",
        title="Cape Verde stun Spain in their first ever World Cup match",
        script=(
            "Spain were supposed to roll through this game. European champions. "
            "Superstars everywhere. But Cape Verde had other plans. In their first "
            "ever World Cup match, they held Spain to a nil nil draw. Their forty "
            "year old goalkeeper Vozinha made save after save, and when the final "
            "whistle blew, he broke down in tears. For Spain, it felt like disaster. "
            "For Cape Verde, it felt like history. This is why the World Cup is different."
        ),
        captions=[
            "Spain were supposed to win easily",
            "Cape Verde had other plans",
            "First ever World Cup match",
            "0-0 vs Spain",
            "Vozinha made save after save",
            "He broke down in tears",
            "This is World Cup history",
        ],
        home_team="Spain",
        away_team="Cape Verde",
        scoreline="0 - 0",
        hashtags=["#WorldCup", "#CapeVerde", "#Spain", "#Soccer", "#Football"],
    )


def generate_video(
    spec: VideoSpec,
    output_path: str | Path,
    assets_dir: str | Path = "assets",
) -> GenerationResult:
    """Render ``spec`` (public content) to a vertical viral-style MP4."""

    if not _pillow_available() or _resolve_ffmpeg() is None:
        raise VideoDependencyError(INSTALL_HINT)

    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg = _resolve_ffmpeg()
    assert ffmpeg is not None

    raw_captions = spec.captions or _caption_pages(spec.script)
    matchup = ""
    if spec.home_team and spec.away_team:
        matchup = f"{spec.home_team.upper()}  vs  {spec.away_team.upper()}"
    scoreline = ""
    if spec.scoreline and (spec.home_team or spec.away_team):
        scoreline = f"{spec.home_team.upper()} {spec.scoreline} {spec.away_team.upper()}".strip()

    # Hard safety gate: if review metadata is present in the source, fail loudly
    # (validate BEFORE sanitizing so accidental leaks are caught, not silently hidden).
    raw_on_screen = [spec.hook, spec.title, matchup, scoreline, spec.watermark, *raw_captions]
    if _contains_internal_metadata(raw_on_screen):
        raise VideoMetadataError("Blocked internal review metadata from appearing in video.")

    captions = [sanitize_video_text(c) for c in raw_captions]
    captions = [c for c in captions if c] or [sanitize_video_text(spec.title) or "World Soccer View"]
    hook = sanitize_video_text(spec.hook) or captions[0]
    takeaway = captions[-1]

    # Belt-and-suspenders: re-check the sanitized, about-to-render text.
    if _contains_internal_metadata([hook, takeaway, matchup, scoreline, *captions]):
        raise VideoMetadataError("Blocked internal review metadata from appearing in video.")

    # Audio: voiceover (optional) + background music (optional).
    clips, music_files = _list_assets(Path(assets_dir))
    tmp = Path(tempfile.mkdtemp(prefix="wsv-video-"))
    try:
        voice_path = _synthesize_voice(spec.script, tmp / "voice", ffmpeg) if spec.script else None
        voice_seconds = _media_duration(ffmpeg, voice_path) if voice_path else None

        scenes = _build_scenes(hook, captions, matchup, scoreline, voice_seconds)
        total = sum(s["duration"] for s in scenes)

        frame_paths = _render_scenes(spec, scenes, tmp)
        _write_srt(output.with_suffix(".srt"), scenes)

        music_path = Path(music_files[0]) if music_files else None
        audio_path = _build_audio(ffmpeg, total, voice_path, music_path, HOOK_SECONDS, tmp / "audio.m4a")

        _encode(ffmpeg, frame_paths, scenes, audio_path, total, output)

        assets_used: list[str] = []
        if voice_path:
            assets_used.append("voiceover (macOS say)")
        if music_path:
            assets_used.append(f"music: {music_path.name}")
        if not music_path and not voice_path:
            assets_used.append("silent track")
        assets_used.append("cinematic generated background (no clips found)" if not clips
                           else f"clips available: {len(clips)} (graphic background used)")

        return GenerationResult(
            output=output,
            srt=output.with_suffix(".srt"),
            scenes=len(scenes),
            voice_used=bool(voice_path),
            music_used=bool(music_path),
            clip_used=False,
            assets_used=assets_used,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _contains_internal_metadata(texts: list[str]) -> bool:
    joined = " ".join(t for t in texts if t).lower()
    return any(term in joined for term in _BLOCKED_TERMS)


# ---------------------------------------------------------------------------
# Scene planning
# ---------------------------------------------------------------------------


def _build_scenes(
    hook: str,
    captions: list[str],
    matchup: str,
    scoreline: str,
    voice_seconds: float | None,
) -> list[dict]:
    """Plan ordered scenes with durations. Voice (if any) covers the body."""

    if voice_seconds and voice_seconds > 1:
        narration = voice_seconds + 0.4
    else:
        narration = sum(max(1.6, len(c.split()) / 2.2) for c in captions)

    card_scenes: list[dict] = []
    if matchup:
        card_scenes.append({"kind": "card", "title": "MATCHUP", "big": matchup})
    if scoreline:
        card_scenes.append({"kind": "card", "title": "FULL TIME", "big": scoreline})

    card_time = min(2.4, narration * 0.12)
    cards_total = card_time * len(card_scenes)
    caption_total = max(narration - cards_total, len(captions) * 1.2)

    weights = [max(1.0, len(c.split())) for c in captions]
    weight_sum = sum(weights) or 1.0
    caption_scenes = [
        {"kind": "caption", "text": caption, "duration": round(caption_total * w / weight_sum, 3)}
        for caption, w in zip(captions, weights)
    ]
    for scene in card_scenes:
        scene["duration"] = round(card_time, 3)

    scenes: list[dict] = [{"kind": "hook", "text": hook, "duration": HOOK_SECONDS}]
    scenes.extend(card_scenes)
    scenes.extend(caption_scenes)
    scenes.append({"kind": "end", "text": WATERMARK, "duration": ENDCARD_SECONDS})

    total = sum(s["duration"] for s in scenes)
    if total > MAX_DURATION:
        scale = (MAX_DURATION - HOOK_SECONDS - ENDCARD_SECONDS) / max(total - HOOK_SECONDS - ENDCARD_SECONDS, 0.1)
        for scene in scenes:
            if scene["kind"] in {"caption", "card"}:
                scene["duration"] = round(scene["duration"] * scale, 3)
    elif total < MIN_DURATION:
        scenes[-1]["duration"] = round(scenes[-1]["duration"] + (MIN_DURATION - total), 3)
    return scenes


def _caption_pages(script: str, words_per_page: int = 6) -> list[str]:
    words = (script or "").split()
    if not words:
        return []
    return [" ".join(words[i : i + words_per_page]) for i in range(0, len(words), words_per_page)]


# ---------------------------------------------------------------------------
# Rendering (Pillow)
# ---------------------------------------------------------------------------


def _pillow_available() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ModuleNotFoundError:
        return False


def _load_font(size: int):
    from PIL import ImageFont

    for path in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:  # noqa: BLE001
                continue
    return ImageFont.load_default()


def _gradient(accent: tuple[int, int, int]):
    from PIL import Image

    base = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND_BOTTOM)
    top = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND_TOP)
    mask = Image.new("L", (1, HEIGHT))
    for y in range(HEIGHT):
        mask.putpixel((0, y), int(255 * (1 - y / HEIGHT)))
    base.paste(top, (0, 0), mask.resize((WIDTH, HEIGHT)))
    return base


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _draw_block(draw, lines: list[str], font, color, center_y: int, line_gap: int = 16) -> None:
    heights = []
    for line in lines:
        bbox = draw.textbbox((0, 0), line, font=font)
        heights.append(bbox[3] - bbox[1])
    total_h = sum(heights) + line_gap * (len(lines) - 1)
    y = center_y - total_h // 2
    for line, h in zip(lines, heights):
        w = draw.textlength(line, font=font)
        draw.text(((WIDTH - w) / 2, y), line, font=font, fill=color)
        y += h + line_gap


def _watermark(draw, text: str) -> None:
    font = _load_font(38)
    w = draw.textlength(text, font=font)
    draw.text(((WIDTH - w) / 2, HEIGHT - 110), text, font=font, fill=WATERMARK_COLOR)


def _render_scene(spec: VideoSpec, scene: dict, index: int):
    from PIL import ImageDraw

    accent = ACCENTS[index % len(ACCENTS)]
    image = _gradient(accent)
    draw = ImageDraw.Draw(image)

    draw.rectangle([0, 0, WIDTH, 16], fill=accent)
    draw.rectangle([0, HEIGHT - 16, WIDTH, HEIGHT], fill=accent)

    kind = scene["kind"]
    if kind == "hook":
        font = _load_font(108)
        lines = _wrap(draw, scene["text"].upper(), font, WIDTH - 140)
        _draw_block(draw, lines, font, HOOK_COLOR, HEIGHT // 2, line_gap=22)
    elif kind == "card":
        label_font = _load_font(46)
        big_font = _load_font(96)
        lw = draw.textlength(scene["title"], font=label_font)
        draw.text(((WIDTH - lw) / 2, HEIGHT // 2 - 220), scene["title"], font=label_font, fill=accent)
        lines = _wrap(draw, scene["big"], big_font, WIDTH - 120)
        _draw_block(draw, lines, big_font, (255, 255, 255), HEIGHT // 2, line_gap=18)
        _watermark(draw, spec.watermark)
    elif kind == "end":
        font = _load_font(72)
        lines = _wrap(draw, spec.watermark, font, WIDTH - 200)
        _draw_block(draw, lines, font, accent, HEIGHT // 2 - 40, line_gap=16)
        sub = _load_font(40)
        follow = "Follow for more"
        fw = draw.textlength(follow, font=sub)
        draw.text(((WIDTH - fw) / 2, HEIGHT // 2 + 70), follow, font=sub, fill=WATERMARK_COLOR)
    else:  # caption
        font = _load_font(78)
        lines = _wrap(draw, scene["text"], font, WIDTH - 160)
        _draw_block(draw, lines, font, CAPTION_COLOR, HEIGHT // 2, line_gap=18)
        _watermark(draw, spec.watermark)

    return image


def _render_scenes(spec: VideoSpec, scenes: list[dict], tmp: Path) -> list[Path]:
    paths: list[Path] = []
    for index, scene in enumerate(scenes):
        image = _render_scene(spec, scene, index)
        path = tmp / f"scene_{index:04d}.png"
        image.save(path)
        paths.append(path)
    return paths


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


def _synthesize_voice(script: str, out_path: Path, ffmpeg: str) -> Path | None:
    """Synthesize narration with macOS `say` into a clean PCM WAV.

    Returns the WAV only if it contains real audio (>= 1s). On machines/CI where
    `say` is unavailable or sandboxed (it may emit an empty file), this returns
    None and the caller falls back to word-paced silent captions.
    """

    if not shutil.which("say"):
        return None
    aiff_path = out_path.with_suffix(".aiff")
    wav_path = out_path.with_suffix(".wav")
    try:
        result = subprocess.run(["say", "-o", str(aiff_path), script], capture_output=True, text=True)
    except Exception:  # noqa: BLE001
        return None
    if result.returncode != 0 or not aiff_path.exists():
        return None

    # Prefer macOS afconvert, then ffmpeg, to produce a standard PCM WAV.
    converted = False
    if shutil.which("afconvert"):
        conv = subprocess.run(
            ["afconvert", str(aiff_path), str(wav_path), "-d", "LEI16@22050", "-f", "WAVE"],
            capture_output=True, text=True,
        )
        converted = conv.returncode == 0 and wav_path.exists()
    if not converted:
        conv = subprocess.run(
            [ffmpeg, "-y", "-i", str(aiff_path), "-ar", "22050", "-ac", "1", str(wav_path)],
            capture_output=True, text=True,
        )
        converted = conv.returncode == 0 and wav_path.exists()

    if not converted:
        return None
    duration = _wav_duration(wav_path)
    if duration is None or duration < 1.0:
        return None  # empty/sandboxed TTS - treat as no voice
    return wav_path


def _wav_duration(path: Path) -> float | None:
    import contextlib
    import wave

    try:
        with contextlib.closing(wave.open(str(path), "rb")) as handle:
            frames = handle.getnframes()
            rate = handle.getframerate()
            if rate:
                return frames / float(rate)
    except Exception:  # noqa: BLE001
        return None
    return None


def _build_audio(
    ffmpeg: str,
    total: float,
    voice: Path | None,
    music: Path | None,
    hook_seconds: float,
    out: Path,
) -> Path | None:
    inputs: list[str] = []
    filters: list[str] = []
    labels: list[str] = []
    idx = 0

    # Output length is bounded with -t below; filters never use apad/atrim (which
    # can hang on looped/padded streams).
    if music and music.exists():
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        vol = 0.12 if voice else 0.30
        filters.append(f"[{idx}:a]volume={vol}[mus]")
        labels.append("[mus]")
        idx += 1

    if voice and voice.exists():
        inputs += ["-i", str(voice)]
        delay = int(hook_seconds * 1000)
        filters.append(f"[{idx}:a]adelay={delay}|{delay},volume=1.7[vo]")
        labels.append("[vo]")
        idx += 1

    if not labels:
        cmd = [
            ffmpeg, "-y", "-f", "lavfi", "-t", f"{total}",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
            "-c:a", "aac", str(out),
        ]
    elif len(labels) == 1:
        filt = filters[0].replace(labels[0], "[a]")
        cmd = [
            ffmpeg, "-y", *inputs, "-filter_complex", filt,
            "-map", "[a]", "-t", f"{total}", "-c:a", "aac", str(out),
        ]
    else:
        filt = ";".join(filters) + ";" + "".join(labels) + f"amix=inputs={len(labels)}:normalize=0:duration=longest[a]"
        cmd = [
            ffmpeg, "-y", *inputs, "-filter_complex", filt,
            "-map", "[a]", "-t", f"{total}", "-c:a", "aac", str(out),
        ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not out.exists():
        return None
    return out


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def _encode(
    ffmpeg: str,
    frame_paths: list[Path],
    scenes: list[dict],
    audio_path: Path | None,
    total: float,
    output: Path,
) -> None:
    concat_lines: list[str] = []
    for frame_path, scene in zip(frame_paths, scenes):
        concat_lines.append(f"file '{frame_path.as_posix()}'")
        concat_lines.append(f"duration {scene['duration']}")
    concat_lines.append(f"file '{frame_paths[-1].as_posix()}'")
    concat_file = frame_paths[-1].parent / "scenes.txt"
    concat_file.write_text("\n".join(concat_lines), encoding="utf-8")

    # Scene durations already sum to a clamped 30-45s window (see _build_scenes),
    # so we rely on the concat length rather than -t (which mis-cuts here).
    cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file)]
    if audio_path and audio_path.exists():
        cmd += ["-i", str(audio_path)]
    cmd += [
        "-map", "0:v:0",
        "-vf", f"scale={WIDTH}:{HEIGHT},format=yuv420p",
        "-r", str(FPS),
        "-c:v", "libx264", "-preset", "veryfast",
    ]
    if audio_path and audio_path.exists():
        cmd += ["-map", "1:a:0", "-c:a", "aac", "-shortest"]
    cmd += ["-movflags", "+faststart", str(output)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise VideoDependencyError(
            "FFmpeg failed to encode the video.\n" + result.stderr.strip()[-800:] + "\n\n" + INSTALL_HINT
        )


# ---------------------------------------------------------------------------
# Assets + utilities
# ---------------------------------------------------------------------------


def _list_assets(assets_dir: Path) -> tuple[list[Path], list[Path]]:
    clips: list[Path] = []
    music: list[Path] = []
    clips_dir = assets_dir / "clips"
    music_dir = assets_dir / "music"
    if clips_dir.exists():
        for ext in ("*.mp4", "*.mov", "*.webm", "*.mkv"):
            clips.extend(sorted(clips_dir.glob(ext)))
    if music_dir.exists():
        for ext in ("*.mp3", "*.m4a", "*.wav", "*.aac", "*.ogg"):
            music.extend(sorted(music_dir.glob(ext)))
    return clips, music


def _resolve_ffmpeg() -> str | None:
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _media_duration(ffmpeg: str, path: Path | None) -> float | None:
    if not path or not path.exists():
        return None
    if path.suffix.lower() == ".wav":
        wav = _wav_duration(path)
        if wav is not None:
            return wav
    result = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True)
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", result.stderr)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _write_srt(path: Path, scenes: list[dict]) -> None:
    def stamp(seconds: float) -> str:
        millis = int(round(seconds * 1000))
        h, millis = divmod(millis, 3_600_000)
        m, millis = divmod(millis, 60_000)
        s, millis = divmod(millis, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{millis:03d}"

    lines: list[str] = []
    cursor = 0.0
    index = 1
    for scene in scenes:
        text = scene.get("text") or scene.get("big") or ""
        start, end = cursor, cursor + scene["duration"]
        cursor = end
        if scene["kind"] in {"hook", "caption", "card"} and text:
            lines += [str(index), f"{stamp(start)} --> {stamp(end)}", text, ""]
            index += 1
    path.write_text("\n".join(lines), encoding="utf-8")
