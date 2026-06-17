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

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

# Voiceover defaults (override in .env). Samantha is the clearest built-in US
# narration voice; install "Ava"/"Zoe (Premium)" in System Settings > Accessibility
# > Spoken Content for an even more natural, trending-style voice and set it here.
DEFAULT_VOICEOVER_VOICE = "Samantha"
DEFAULT_VOICEOVER_RATE = "188"

# ElevenLabs (preferred when ELEVENLABS_API_KEY is set). Default voice "Adam".
ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
DEFAULT_ELEVENLABS_VOICE_ID = "pNInz6obpgDQGcFmaJgB"  # Adam
DEFAULT_ELEVENLABS_MODEL = "eleven_multilingual_v2"

WIDTH = 1080
HEIGHT = 1920
FPS = 24
MIN_DURATION = 30.0
MAX_DURATION = 60.0
# Football-edit pacing: a new visual at least this often (never static > ~2s).
BEAT_TARGET = 1.7
BEAT_MAX = 2.0
HOOK_SECONDS = 3.0
ENDCARD_SECONDS = 1.4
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

    tmp = Path(tempfile.mkdtemp(prefix="wsv-video-"))
    try:
        # Voiceover: ElevenLabs (if configured) else macOS `say`. Starts immediately.
        voice_path, voice_engine = _make_voice(spec.script, tmp, ffmpeg)
        voice_seconds = _media_duration(ffmpeg, voice_path) if voice_path else None

        # Background media: local assets + royalty-free Pexels footage/photos.
        backgrounds, media_note = _gather_media(spec, Path(assets_dir))

        # Football-edit pacing: a new visual every ~1.7s (<=2s), captions chunked short.
        beats = _build_beats(hook, spec.script, captions, scoreline, voice_seconds, bool(backgrounds))
        total = sum(b["duration"] for b in beats)
        _write_srt(output.with_suffix(".srt"), beats)

        scene_renders = _prepare_scene_renders(spec, beats, backgrounds, tmp)

        _, music_files = _list_assets(Path(assets_dir))
        music_path = _select_music_tiered(Path(assets_dir), _music_tier(spec), music_files)
        # Voice starts immediately (no lead silence) for football-edit energy.
        audio_path = _build_audio(ffmpeg, total, voice_path, music_path, 0.0, tmp / "audio.m4a")

        _encode_scenes(ffmpeg, scene_renders, audio_path, tmp, output)

        clip_used = any(r["is_video"] for r in scene_renders)
        assets_used: list[str] = []
        assets_used.append(f"voiceover: {voice_engine}")
        assets_used.append(f"music: {music_path.name} (tier {_music_tier(spec)})" if music_path else "music: none")
        assets_used.append(media_note)
        assets_used.append(f"pacing: {len(beats)} beats, ~{round(total / max(1, len(beats)), 1)}s each")

        return GenerationResult(
            output=output,
            srt=output.with_suffix(".srt"),
            scenes=len(beats),
            voice_used=bool(voice_path),
            music_used=bool(music_path),
            clip_used=clip_used,
            assets_used=assets_used,
        )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _make_voice(script: str, tmp: Path, ffmpeg: str) -> tuple[Path | None, str]:
    """Return (voice_path, engine_label). Prefers ElevenLabs, falls back to say."""

    if not script:
        return None, "none"
    eleven = _synthesize_voice_elevenlabs(script, tmp / "voice_el", ffmpeg)
    if eleven:
        return eleven, "ElevenLabs"
    voice = os.getenv("VOICEOVER_VOICE", DEFAULT_VOICEOVER_VOICE)
    rate = os.getenv("VOICEOVER_RATE", DEFAULT_VOICEOVER_RATE)
    say = _synthesize_voice(script, tmp / "voice", ffmpeg, voice, rate)
    if say:
        return say, f"macOS say ({voice})"
    return None, "none (TTS unavailable - silent)"


def _gather_media(spec: VideoSpec, assets_dir: Path) -> tuple[list[Path], str]:
    """Collect background media: local assets first, then royalty-free Pexels."""

    local_clips, _ = _list_assets(assets_dir)
    local_images = _list_images(assets_dir)
    media: list[Path] = [*local_clips, *local_images]
    note_parts = []
    if media:
        note_parts.append(f"{len(local_clips)} local clip(s), {len(local_images)} local photo(s)")

    fetched: list[Path] = []
    try:
        import media_fetcher

        if media_fetcher.have_pexels_key():
            fetched = media_fetcher.fetch_broll(
                _media_queries(spec), out_dir=assets_dir, max_videos=9, max_photos=6
            )
            media = [*media, *[p for p in fetched if p not in media]]
    except Exception:  # noqa: BLE001 - fetching is best-effort.
        fetched = []

    if fetched:
        note_parts.append(f"{len(fetched)} royalty-free Pexels file(s)")
    if not media:
        note_parts.append("cinematic generated background (add PEXELS_API_KEY or assets/clips for footage)")
    return media, "; ".join(note_parts)


def _media_queries(spec: VideoSpec) -> list[str]:
    # Varied so the edit changes look every beat: crowds, players, action, atmosphere.
    queries = [
        "soccer stadium crowd",
        "football fans celebrating",
        "football match action",
        "soccer player close up",
        "goalkeeper save",
        "football crowd cheering",
        "soccer ball net goal",
        "stadium lights night",
        "football trophy",
        "soccer celebration",
    ]
    if spec.home_team:
        queries.insert(0, f"{spec.home_team} football")
    if spec.away_team:
        queries.insert(1, f"{spec.away_team} football")
    return queries


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _contains_internal_metadata(texts: list[str]) -> bool:
    joined = " ".join(t for t in texts if t).lower()
    return any(term in joined for term in _BLOCKED_TERMS)


# ---------------------------------------------------------------------------
# Scene planning
# ---------------------------------------------------------------------------


def _build_beats(
    hook: str,
    script: str,
    captions: list[str],
    scoreline: str,
    voice_seconds: float | None,
    media_available: bool,
) -> list[dict]:
    """Plan fast football-edit beats: a new visual every ~1.7s (<=2s).

    Returns ordered beats of kind hook/caption/score/end, each with a short
    on-screen text and a duration. The voiceover (if any) sets the total length.
    """

    import math

    chunks = _caption_pages(script, 4) if script else [c for c in captions if c]
    if not chunks:
        chunks = [hook]

    if voice_seconds and voice_seconds > 1:
        total = voice_seconds + 1.0
    else:
        total = len(chunks) * BEAT_TARGET + HOOK_SECONDS
    total = max(MIN_DURATION, min(MAX_DURATION, total))

    num_beats = max(8, int(round(total / BEAT_TARGET)))
    if total / num_beats > BEAT_MAX:
        num_beats = int(math.ceil(total / BEAT_MAX))
    beat_dur = round(total / num_beats, 3)

    hook_beats = max(1, int(round(HOOK_SECONDS / beat_dur)))
    hook_beats = min(hook_beats, max(1, num_beats - 3))
    end_index = num_beats - 1
    score_index = int(num_beats * 0.45) if scoreline else -1

    beats: list[dict] = []
    caption_positions: list[int] = []
    for i in range(num_beats):
        if i < hook_beats:
            beats.append({"kind": "hook", "text": hook, "duration": beat_dur})
        elif i == end_index:
            beats.append({"kind": "end", "text": WATERMARK, "duration": beat_dur})
        elif i == score_index:
            beats.append({"kind": "score", "text": scoreline, "duration": beat_dur})
        else:
            caption_positions.append(i)
            beats.append({"kind": "caption", "text": "", "duration": beat_dur})

    count = len(caption_positions)
    for j, pos in enumerate(caption_positions):
        beats[pos]["text"] = chunks[int(j * len(chunks) / count)] if count else chunks[0]
    return beats


def _caption_pages(script: str, words_per_page: int = 4) -> list[str]:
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
    elif kind == "score":
        label_font = _load_font(46)
        big_font = _load_font(96)
        label = "FULL TIME"
        lw = draw.textlength(label, font=label_font)
        draw.text(((WIDTH - lw) / 2, HEIGHT // 2 - 220), label, font=label_font, fill=accent)
        lines = _wrap(draw, scene["text"], big_font, WIDTH - 120)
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


VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv"}


def _prepare_scene_renders(
    spec: VideoSpec,
    beats: list[dict],
    backgrounds: list[Path],
    tmp: Path,
) -> list[dict]:
    """For each beat, choose a background (rotating footage/photo) and a
    transparent text overlay (hook/caption/score/end). With no media, fall back
    to opaque generated frames so it still works offline.

    Media rotates every beat so no clip/photo repeats back-to-back (football-edit
    pacing: a new visual every beat).
    """

    media = [b for b in backgrounds if b.exists()]
    renders: list[dict] = []

    for index, beat in enumerate(beats):
        kind = beat["kind"]
        duration = beat["duration"]

        if not media:
            bg = tmp / f"scene_{index:04d}.png"
            _render_scene(spec, beat, index).save(bg)
            renders.append({"bg": bg, "is_video": False, "overlay": None, "duration": duration})
            continue

        source = media[index % len(media)]
        overlay = tmp / f"overlay_{index:04d}.png"
        if kind == "hook":
            _render_hook_overlay(spec, beat["text"], index).save(overlay)
        elif kind == "score":
            _render_score_overlay(spec, beat["text"], index).save(overlay)
        elif kind == "end":
            _render_end_overlay(spec, index).save(overlay)
        else:
            _render_caption_overlay(spec, beat["text"], index).save(overlay)
        renders.append(
            {
                "bg": source,
                "is_video": source.suffix.lower() in VIDEO_EXTS,
                "overlay": overlay,
                "duration": duration,
            }
        )
    return renders


def _render_hook_overlay(spec: VideoSpec, text: str, index: int):
    """Transparent overlay: darkened frame + big centered hook text over footage."""

    from PIL import Image, ImageDraw

    accent = ACCENTS[index % len(ACCENTS)]
    image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 110))  # darken footage for punch
    draw = ImageDraw.Draw(image)
    draw.rectangle([0, 0, WIDTH, 16], fill=(*accent, 240))
    draw.rectangle([0, HEIGHT - 16, WIDTH, HEIGHT], fill=(*accent, 240))

    font = _load_font(104)
    lines = _wrap(draw, text.upper(), font, WIDTH - 130)
    heights = [draw.textbbox((0, 0), ln, font=font)[3] - draw.textbbox((0, 0), ln, font=font)[1] for ln in lines]
    total_h = sum(heights) + 22 * (len(lines) - 1)
    y = HEIGHT // 2 - total_h // 2
    for line, h in zip(lines, heights):
        w = draw.textlength(line, font=font)
        x = (WIDTH - w) / 2
        draw.text((x + 4, y + 4), line, font=font, fill=(0, 0, 0, 220))
        draw.text((x, y), line, font=font, fill=(*HOOK_COLOR, 255))
        y += h + 22
    return image


def _render_score_overlay(spec: VideoSpec, text: str, index: int):
    """Transparent overlay: a score graphic over footage."""

    from PIL import Image, ImageDraw

    accent = ACCENTS[index % len(ACCENTS)]
    image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    panel_top, panel_bottom = HEIGHT // 2 - 200, HEIGHT // 2 + 200
    draw.rectangle([60, panel_top, WIDTH - 60, panel_bottom], fill=(0, 0, 0, 170))
    draw.rectangle([60, panel_top, WIDTH - 60, panel_top + 10], fill=(*accent, 255))

    label_font = _load_font(46)
    big_font = _load_font(104)
    label = "FULL TIME"
    lw = draw.textlength(label, font=label_font)
    draw.text(((WIDTH - lw) / 2, panel_top + 50), label, font=label_font, fill=(*accent, 255))
    lines = _wrap(draw, text, big_font, WIDTH - 180)
    _draw_block(draw, lines, big_font, (255, 255, 255), HEIGHT // 2 + 40, line_gap=14)
    return image


def _render_end_overlay(spec: VideoSpec, index: int):
    """Transparent overlay: watermark + follow prompt over footage."""

    from PIL import Image, ImageDraw

    accent = ACCENTS[index % len(ACCENTS)]
    image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 120))
    draw = ImageDraw.Draw(image)
    font = _load_font(76)
    lines = _wrap(draw, spec.watermark, font, WIDTH - 200)
    _draw_block(draw, lines, font, (*accent, 255), HEIGHT // 2 - 30, line_gap=16)
    sub = _load_font(42)
    follow = "Follow for more"
    fw = draw.textlength(follow, font=sub)
    draw.text(((WIDTH - fw) / 2, HEIGHT // 2 + 80), follow, font=sub, fill=(*CAPTION_COLOR, 255))
    return image


def _render_caption_overlay(spec: VideoSpec, text: str, index: int):
    """Transparent RGBA overlay: bottom scrim + caption + watermark, for use over footage."""

    from PIL import Image, ImageDraw

    accent = ACCENTS[index % len(ACCENTS)]
    image = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    # Readability scrim along the bottom third.
    scrim_top = HEIGHT - 760
    for y in range(scrim_top, HEIGHT):
        alpha = int(200 * (y - scrim_top) / (HEIGHT - scrim_top))
        draw.line([(0, y), (WIDTH, y)], fill=(0, 0, 0, min(200, alpha)))

    draw.rectangle([0, 0, WIDTH, 14], fill=(*accent, 235))
    draw.rectangle([0, HEIGHT - 14, WIDTH, HEIGHT], fill=(*accent, 235))

    font = _load_font(82)
    lines = _wrap(draw, text, font, WIDTH - 150)
    # Caption sits in the lower third with a subtle shadow for legibility.
    heights = [draw.textbbox((0, 0), ln, font=font)[3] - draw.textbbox((0, 0), ln, font=font)[1] for ln in lines]
    total_h = sum(heights) + 16 * (len(lines) - 1)
    y = HEIGHT - 430 - total_h // 2
    for line, h in zip(lines, heights):
        w = draw.textlength(line, font=font)
        x = (WIDTH - w) / 2
        draw.text((x + 3, y + 3), line, font=font, fill=(0, 0, 0, 200))
        draw.text((x, y), line, font=font, fill=(*CAPTION_COLOR, 255))
        y += h + 16

    wm_font = _load_font(38)
    wm_w = draw.textlength(spec.watermark, font=wm_font)
    draw.text(((WIDTH - wm_w) / 2, HEIGHT - 110), spec.watermark, font=wm_font, fill=(*WATERMARK_COLOR, 235))
    return image


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


def _synthesize_voice_elevenlabs(script: str, out_path: Path, ffmpeg: str) -> Path | None:
    """Synthesize narration via ElevenLabs. Returns an MP3 path, or None if the
    key is missing or the request fails (caller then falls back to `say`)."""

    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        return None
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", DEFAULT_ELEVENLABS_VOICE_ID).strip()
    model = os.getenv("ELEVENLABS_MODEL", DEFAULT_ELEVENLABS_MODEL).strip()
    mp3_path = out_path.with_suffix(".mp3")
    try:
        import requests

        resp = requests.post(
            f"{ELEVENLABS_TTS_URL}/{voice_id}",
            headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
            params={"output_format": "mp3_44100_128"},
            json={
                "text": script,
                "model_id": model,
                # Energetic, dramatic, football-edit delivery (not news/documentary):
                # lower stability = more dynamic, higher style = more expressive.
                "voice_settings": {
                    "stability": 0.32,
                    "similarity_boost": 0.85,
                    "style": 0.55,
                    "use_speaker_boost": True,
                },
            },
            timeout=120,
        )
    except Exception:  # noqa: BLE001 - best-effort; fall back to say.
        return None
    if resp.status_code != 200 or not resp.content:
        return None
    mp3_path.write_bytes(resp.content)
    if mp3_path.stat().st_size < 1024:
        return None
    return mp3_path


def _synthesize_voice(
    script: str,
    out_path: Path,
    ffmpeg: str,
    voice: str = DEFAULT_VOICEOVER_VOICE,
    rate: str = DEFAULT_VOICEOVER_RATE,
) -> Path | None:
    """Synthesize narration with macOS `say` into a clean PCM WAV.

    ``voice`` and ``rate`` (words/min) control the narration. Returns the WAV only
    if it contains real audio (>= 1s). On machines/CI where `say` is unavailable
    or sandboxed (it may emit an empty file), this returns None and the caller
    falls back to word-paced silent captions.
    """

    if not shutil.which("say"):
        return None
    aiff_path = out_path.with_suffix(".aiff")
    wav_path = out_path.with_suffix(".wav")
    say_cmd = ["say"]
    if voice:
        say_cmd += ["-v", voice]
    if rate:
        say_cmd += ["-r", str(rate)]
    say_cmd += ["-o", str(aiff_path), script]
    try:
        result = subprocess.run(say_cmd, capture_output=True, text=True)
        if result.returncode != 0 and voice:
            # Requested voice may not be installed; retry with the system default.
            result = subprocess.run(
                ["say", "-r", str(rate), "-o", str(aiff_path), script],
                capture_output=True, text=True,
            )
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
        vol = _music_volume(bool(voice))
        filters.append(f"[{idx}:a]volume={vol}[mus]")
        labels.append("[mus]")
        idx += 1

    if voice and voice.exists():
        inputs += ["-i", str(voice)]
        delay = int(max(0.0, hook_seconds) * 1000)
        # Voice at full level; music is ducked low so narration is always clear.
        delay_filter = f"adelay={delay}|{delay}," if delay > 0 else ""
        filters.append(f"[{idx}:a]{delay_filter}volume=1.0[vo]")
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


def _encode_scenes(
    ffmpeg: str,
    scene_renders: list[dict],
    audio_path: Path | None,
    tmp: Path,
    output: Path,
) -> None:
    """Build one clip per scene (footage/photo/card + optional caption overlay),
    concatenate them, then mux the audio."""

    base = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}"
    scene_files: list[Path] = []
    for index, render in enumerate(scene_renders):
        scene_file = tmp / f"clip_{index:04d}.mp4"
        duration = max(0.5, float(render["duration"]))
        cmd = [ffmpeg, "-y"]
        if render["is_video"]:
            cmd += ["-stream_loop", "-1", "-i", str(render["bg"])]
        else:
            cmd += ["-loop", "1", "-i", str(render["bg"])]

        overlay = render.get("overlay")
        if overlay:
            cmd += ["-i", str(overlay)]
            filt = f"[0:v]{base}[bg];[bg][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
        else:
            filt = f"[0:v]{base},format=yuv420p[v]"

        cmd += [
            "-filter_complex", filt, "-map", "[v]",
            "-t", f"{duration}", "-an",
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            str(scene_file),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0 or not scene_file.exists():
            raise VideoDependencyError(
                "FFmpeg failed building a scene clip.\n" + result.stderr.strip()[-700:] + "\n\n" + INSTALL_HINT
            )
        scene_files.append(scene_file)

    concat_file = tmp / "clips.txt"
    concat_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in scene_files), encoding="utf-8")

    cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file)]
    if audio_path and audio_path.exists():
        cmd += ["-i", str(audio_path)]
    cmd += ["-map", "0:v:0", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-r", str(FPS)]
    if audio_path and audio_path.exists():
        cmd += ["-map", "1:a:0", "-c:a", "aac", "-shortest"]
    cmd += ["-movflags", "+faststart", str(output)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise VideoDependencyError(
            "FFmpeg failed to concatenate scenes.\n" + result.stderr.strip()[-800:] + "\n\n" + INSTALL_HINT
        )


# ---------------------------------------------------------------------------
# Assets + utilities
# ---------------------------------------------------------------------------


MUSIC_EXTS = ("*.mp3", "*.m4a", "*.wav", "*.aac", "*.ogg")

# Content tier -> music style (drop royalty-free tracks into assets/music/<tier>):
#   tier1: World Cup / Club World Cup / international  -> Brazilian/cinematic phonk (energy 8)
#   tier2: shock upsets / underdogs / historic moments -> dark/aggressive phonk   (energy 9)
#   tier3: transfers / Fabrizio / breaking news        -> fast trap               (energy 7)
#   tier4: player stories / legacies / comebacks/injury -> emotional/piano trap    (energy 6)
TIER1_TERMS = ("world cup", "club world cup", "international", "fifa")
TIER2_TERMS = ("shock", "upset", "stun", "underdog", "historic", "history", "miracle", "comeback")
TIER3_TERMS = ("transfer", "fabrizio", "signing", "deal", "medical", "here we go", "breaking")
TIER4_TERMS = ("injury", "injured", "legacy", "retire", "return", "emotional", "tears")


def _music_tier(spec: VideoSpec) -> str:
    text = " ".join(
        [spec.hook or "", spec.title or "", spec.script or "", " ".join(spec.hashtags or [])]
    ).lower()
    if any(t in text for t in TIER2_TERMS):
        return "tier2"
    if any(t in text for t in TIER1_TERMS):
        return "tier1"
    if any(t in text for t in TIER3_TERMS):
        return "tier3"
    if any(t in text for t in TIER4_TERMS):
        return "tier4"
    return "tier1"


def _select_music_tiered(assets_dir: Path, tier: str, music_files: list[Path]) -> Path | None:
    """Pick a track: MUSIC_FILE env, else the tier subfolder, else assets/music root."""

    pinned = os.getenv("MUSIC_FILE", "").strip()
    if pinned and Path(pinned).exists():
        return Path(pinned)

    tier_dir = assets_dir / "music" / tier
    if tier_dir.exists():
        tier_tracks: list[Path] = []
        for ext in MUSIC_EXTS:
            tier_tracks.extend(sorted(tier_dir.glob(ext)))
        if tier_tracks:
            return tier_tracks[0]
    return music_files[0] if music_files else None


def _music_volume(has_voice: bool) -> float:
    """Background music volume; ducked under voiceover. Override with MUSIC_VOLUME.

    Mix target: voice 100%, music ~15-20% so narration is always clear.
    """

    env = os.getenv("MUSIC_VOLUME", "").strip()
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    return 0.18 if has_voice else 0.35


def _list_images(assets_dir: Path) -> list[Path]:
    images: list[Path] = []
    images_dir = assets_dir / "images"
    if images_dir.exists():
        for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
            images.extend(sorted(images_dir.glob(ext)))
    return images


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
        text = scene.get("text") or ""
        start, end = cursor, cursor + scene["duration"]
        cursor = end
        if scene["kind"] in {"hook", "caption", "score"} and text:
            lines += [str(index), f"{stamp(start)} --> {stamp(end)}", text, ""]
            index += 1
    path.write_text("\n".join(lines), encoding="utf-8")
