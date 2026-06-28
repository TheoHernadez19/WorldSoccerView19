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
import time
from dataclasses import dataclass, field
from pathlib import Path

import music

# Voiceover defaults (override in .env). Samantha is the clearest built-in US
# narration voice; install "Ava"/"Zoe (Premium)" in System Settings > Accessibility
# > Spoken Content for an even more natural, trending-style voice and set it here.
DEFAULT_VOICEOVER_VOICE = "Samantha"
DEFAULT_VOICEOVER_RATE = "188"

# ElevenLabs (preferred when ELEVENLABS_API_KEY is set). Default voice "Adam".
ELEVENLABS_TTS_URL = "https://api.elevenlabs.io/v1/text-to-speech"
DEFAULT_ELEVENLABS_VOICE_ID = "pNInz6obpgDQGcFmaJgB"  # Adam
DEFAULT_ELEVENLABS_MODEL = "eleven_multilingual_v2"
DEFAULT_EDGE_TTS_VOICE = "en-US-AndrewMultilingualNeural"
DEFAULT_EDGE_TTS_RATE = "+10%"
VOICEOVER_OUTRO = "Like and subscribe for more short stories with WorldSoccerView."
MAX_NARRATION_WORDS = 78
TARGET_NARRATION_WORDS = 72
WORDS_PER_SECOND = 2.35

# Template phrases that must never appear in narration or captions.
_BANNED_NARRATION_RES = (
    re.compile(r"[^.!?]+\bis the name on everyone'?s lips\b[^.!?]*[.!?]?\s*", re.IGNORECASE),
    re.compile(r"on the world cup stage[^.!?]*[.!?]?\s*", re.IGNORECASE),
    re.compile(r"every pass,\s*every run[^.!?]*[.!?]?\s*", re.IGNORECASE),
    re.compile(r"this headline is still trending everywhere\.?\s*", re.IGNORECASE),
    re.compile(r"fans still breaking down every detail\.?\s*", re.IGNORECASE),
)
_GENERIC_HOOK_SUFFIXES = (
    " WORLD CUP MOMENT",
    " STRIKES",
    " DID IT AGAIN",
    " MASTERCLASS",
    " TOOK OVER",
    " HAT TRICK ENERGY",
    " SHOWED UP",
)

WIDTH = 1080
HEIGHT = 1920
FPS = 24
MIN_DURATION = 30.0
MAX_DURATION = 30.0
TARGET_DURATION = 30.0
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv"}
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
    event_title: str = ""
    post_id: str = ""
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


def _clip_agent_enabled() -> bool:
    return os.getenv("CLIP_AGENT_ENFORCE", "1").strip().lower() not in {"0", "false", "no", "off"}


def _script_agent_enabled() -> bool:
    return os.getenv("SCRIPT_AGENT_ENFORCE", "1").strip().lower() not in {"0", "false", "no", "off"}


def generate_video(
    spec: VideoSpec,
    output_path: str | Path,
    assets_dir: str | Path = "assets",
    *,
    fast_preview: bool = False,
    skip_clip_check: bool = False,
    skip_script_agent: bool = False,
    post: dict | None = None,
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
        # Resolve story-specific footage first; Reel scouts and self-corrects before voice/render.
        clip_check_note = ""
        if not skip_clip_check and _clip_agent_enabled():
            from agents.clip_agent import Reel, ClipRelevanceError

            reel = Reel(assets_dir=assets_dir)
            backgrounds, media_note, clip_result = reel.correct_and_gather(
                spec, fast_preview=fast_preview,
            )
            if not clip_result.passed:
                detail = "; ".join(clip_result.issues) or "no story-specific video clip"
                tried = ", ".join(clip_result.corrections) or "no corrections helped"
                raise ClipRelevanceError(
                    f"{reel.name} blocked {spec.post_id or spec.title}: {detail} [{tried}]"
                )
            reel._register_result(clip_result)
            fix_note = f" ({', '.join(clip_result.corrections)})" if clip_result.corrections else ""
            clip_check_note = (
                f"Reel: {clip_result.primary_clip} "
                f"(score {clip_result.primary_score:.1f}{fix_note})"
            )
        else:
            backgrounds, media_note = _gather_media(spec, Path(assets_dir), fast_preview=fast_preview)

        if not skip_script_agent and _script_agent_enabled():
            from agents.script_agent import Marco, ScriptError

            try:
                narration = Marco().ensure_for_generation(spec, post=post)
            except ScriptError:
                raise
        else:
            narration = _voiceover_script(spec)
        # Voiceover: ElevenLabs (if configured) else macOS `say`. Starts immediately.
        voice_path, voice_engine = _make_voice(narration, tmp, ffmpeg)
        voice_seconds = _media_duration(ffmpeg, voice_path) if voice_path else None

        # Music category drives both the track choice and the visual pacing.
        category = music.detect_category(spec)
        beat_target, beat_max = music.beat_pacing(category)
        music_path = music.select_music_for_story(spec, assets_dir)

        # Football-edit pacing: a new visual every beat (<= category max), captions short.
        captions = [sanitize_video_text(c) for c in _caption_pages(narration)]
        captions = [c for c in captions if c] or [sanitize_video_text(spec.title) or "World Soccer View"]
        beats = _build_beats(
            hook, narration, captions, scoreline, TARGET_DURATION, bool(backgrounds), beat_target, beat_max
        )
        total = TARGET_DURATION
        beats = _rescale_beats(beats, total)
        if voice_seconds and voice_seconds > MAX_DURATION + 0.25:
            note = f"voice {voice_seconds:.1f}s exceeds {MAX_DURATION:.0f}s cap — output trimmed to {total:.0f}s"
            assets_note = f"{media_note}; {note}" if media_note else note
            media_note = assets_note
        _write_srt(output.with_suffix(".srt"), beats)

        scene_renders = _prepare_scene_renders(spec, beats, backgrounds, tmp)

        if not skip_clip_check and _clip_agent_enabled():
            from agents.clip_agent import Reel

            Reel(assets_dir=assets_dir).enforce_scene_renders(spec, scene_renders)

        try:
            from agents.clip_agent import save_clip_manifest

            save_clip_manifest(output, spec, scene_renders)
        except Exception:  # noqa: BLE001 - manifest is optional metadata.
            pass

        # Voice starts immediately (no lead silence) for football-edit energy.
        audio_path = _build_audio(ffmpeg, total, voice_path, music_path, 0.0, tmp / "audio.m4a")

        _encode_scenes(ffmpeg, scene_renders, audio_path, tmp, output, total_duration=total)

        clip_used = any(r["is_video"] for r in scene_renders)
        assets_used: list[str] = []
        assets_used.append(f"voiceover: {voice_engine}")
        assets_used.append(
            f"music: {music_path.name} (category: {category})" if music_path
            else f"music: none (add tracks to assets/music/{category}/)"
        )
        assets_used.append(media_note)
        if clip_check_note:
            assets_used.append(clip_check_note)
        assets_used.append(f"pacing: {len(beats)} beats, ~{round(total / max(1, len(beats)), 1)}s each ({category})")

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
    """Return (voice_path, engine_label). ElevenLabs → Edge TTS → macOS say."""

    try:
        from dotenv import load_dotenv

        load_dotenv()
    except Exception:  # noqa: BLE001
        pass

    if not script:
        return None, "none"
    narration = _normalize_for_tts(script)
    if not _prefer_edge_tts() and not _elevenlabs_quota_paused():
        eleven = _synthesize_voice_elevenlabs(narration, tmp / "voice_el", ffmpeg)
        if eleven:
            return eleven, "ElevenLabs"
    edge = _synthesize_voice_edge_tts(narration, tmp / "voice_edge", ffmpeg)
    if edge:
        return edge, f"Edge TTS ({os.getenv('EDGE_TTS_VOICE', DEFAULT_EDGE_TTS_VOICE)})"
    voice = os.getenv("VOICEOVER_VOICE", DEFAULT_VOICEOVER_VOICE)
    rate = os.getenv("VOICEOVER_RATE", DEFAULT_VOICEOVER_RATE)
    if len(script.split()) >= 50:
        rate = os.getenv("VOICEOVER_RATE_SLOW", "165")
    say = _synthesize_voice(narration, tmp / "voice", ffmpeg, voice, rate)
    if say:
        return say, f"macOS say ({voice})"
    return None, "none (TTS unavailable - silent)"


def _sanitize_narration(text: str) -> str:
    """Remove banned template phrases from any narration or caption text."""

    cleaned = (text or "").strip()
    for pattern in _BANNED_NARRATION_RES:
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;.")
    return cleaned


def _trim_words(text: str, limit: int) -> str:
    words = (text or "").split()
    if len(words) <= limit:
        return text.strip()
    trimmed = " ".join(words[:limit]).rstrip(",;:")
    if trimmed and trimmed[-1] not in ".!?":
        trimmed += "."
    return trimmed


def _trim_sentences(text: str, max_words: int) -> str:
    """Trim to a word budget without cutting mid-sentence."""

    cleaned = (text or "").strip()
    if not cleaned:
        return cleaned
    words = cleaned.split()
    if len(words) <= max_words:
        return cleaned
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", cleaned) if s.strip()]
    if not sentences:
        return _trim_words(cleaned, max_words)
    kept: list[str] = []
    count = 0
    for sentence in sentences:
        sentence_words = len(sentence.split())
        if count + sentence_words > max_words:
            break
        kept.append(sentence)
        count += sentence_words
    if kept:
        return " ".join(kept).strip()
    return _trim_words(sentences[0], max_words)


def _estimate_speech_seconds(text: str, *, words_per_second: float = WORDS_PER_SECOND) -> float:
    words = len((text or "").split())
    if words <= 0:
        return 0.0
    rate = os.getenv("EDGE_TTS_RATE", DEFAULT_EDGE_TTS_RATE).strip() or DEFAULT_EDGE_TTS_RATE
    wps = words_per_second
    match = re.search(r"([+-]\d+)%", rate)
    if match:
        wps *= 1.0 + int(match.group(1)) / 100.0
    return words / max(wps, 1.0)


def _fit_parts_to_word_budget(parts: list[str], max_words: int) -> str:
    """Join narration parts, dropping trailing sentences before dropping the outro."""

    chunks: list[str] = []
    for part in parts:
        part = (part or "").strip().rstrip(".")
        if part:
            chunks.append(part)
    if not chunks:
        return ""

    sentences: list[str] = []
    for chunk in chunks:
        for sentence in re.split(r"(?<=[.!?])\s+", chunk):
            sentence = sentence.strip()
            if sentence:
                sentences.append(sentence)

    kept: list[str] = []
    count = 0
    for sentence in sentences:
        sentence_words = len(sentence.split())
        if count + sentence_words > max_words:
            break
        kept.append(sentence.rstrip("."))
        count += sentence_words
    if not kept and sentences:
        kept = [_trim_sentences(sentences[0], max_words).rstrip(".")]
    result = ". ".join(s.rstrip(".") for s in kept if s).strip()
    if result and result[-1] not in ".!?":
        result += "."
    return result


def _incomplete_sentence_issues(text: str) -> list[str]:
    issues: list[str] = []
    dangling = (
        r"\btrying to\.$",
        r"\bgoing to\.$",
        r"\babout to\.$",
        r"\bmeant to\.$",
        r"\bused to\.$",
        r"\bhas to\.$",
        r"\bhave to\.$",
        r"\bneed to\.$",
        r"\bban under\.$",
        r"\.\.\.$",
    )
    for sentence in re.split(r"(?<=[.!?])\s+", (text or "").strip()):
        sentence = sentence.strip()
        if not sentence:
            continue
        if sentence[-1] not in ".!?":
            issues.append(f"unfinished sentence: {sentence[:72]}")
            continue
        if any(re.search(pattern, sentence, re.IGNORECASE) for pattern in dangling):
            issues.append(f"incomplete sentence: {sentence[:72]}")
    return issues


def _normalize_for_tts(text: str) -> str:
    """Smooth punctuation so TTS reads naturally without odd mid-sentence pauses."""

    cleaned = _sanitize_narration(text)
    cleaned = cleaned.replace("\u2014", ". ").replace("\u2013", ", ").replace("—", ". ").replace("–", ", ")
    # Hyphenated names/scorelines stay intact; other dashes become commas.
    cleaned = re.sub(r"(?<!\w)-(?!\w)", ", ", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned)
    cleaned = re.sub(r",\s*,", ", ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    # Short clauses read better with periods than long comma chains.
    cleaned = re.sub(r",\s+(and|but|so)\s+", r". \1 ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+\.", ".", cleaned)
    return cleaned.strip()


def _spoken_hook(hook: str, *, player: str = "") -> str:
    """Turn ALL CAPS on-screen hooks into spoken narration when they add value."""

    phrase = (hook or "").strip().rstrip(".!?")
    if not phrase:
        return ""
    upper = phrase.upper()
    if any(upper.endswith(suffix) or suffix.strip() in upper for suffix in _GENERIC_HOOK_SUFFIXES):
        return ""
    if player and player.upper() in upper:
        return ""
    if phrase.isupper():
        words = phrase.split()
        if len(words) <= 6:
            subject = words[-1].title()
            if subject.lower() in {"moment", "history", "energy", "alert", "drama", "story", "football", "cup"}:
                return ""
            if "HISTORY" in upper:
                return f"{subject} just made history"
            return phrase.title()
        return phrase.title()
    return phrase


def _voiceover_script(spec: VideoSpec, target_seconds: float = TARGET_DURATION) -> str:
    """Build one flowing narration with a consistent subscribe outro."""

    from agents.script_agent import Marco

    return Marco().compose_spoken_script(spec)


def _varied_player_intro(player: str, headline: str, seed: int) -> str:
    last = player.split()[-1]
    templates = [
        f"Stop scrolling, {player} just sent the internet into meltdown",
        f"The whole tournament is talking about one man, {player}",
        f"You need to see what {player} did in this one",
        f"{last} at the World Cup, and this is not a normal night",
        f"Forget the noise around everyone else, {player} is the headline",
        f"This is why {player} still owns the biggest moments",
        f"{player} did something here that fans will not forget",
        f"The spotlight found {player} again, and he delivered",
        f"If you blinked, you missed why {player} is trending everywhere",
        f"{last} just gave us another World Cup moment worth replaying",
    ]
    if "history" in headline.lower() or "record" in headline.lower():
        templates.insert(0, f"{player} just added another line to the history books")
    if "masterclass" in headline.lower():
        templates.insert(1, f"That was a masterclass, and {player} was the teacher")
    return templates[seed % len(templates)]


def _postprocess_voice_audio(ffmpeg: str, path: Path) -> Path:
    """Trim only leading/trailing silence so narration plays continuously."""

    if not path.exists():
        return path
    cleaned = path.with_name(f"{path.stem}_clean{path.suffix}")
    filter_chain = (
        "silenceremove=start_periods=1:start_duration=0.08:start_threshold=-42dB:detection=peak,"
        "areverse,silenceremove=start_periods=1:start_duration=0.12:start_threshold=-42dB:detection=peak,areverse"
    )
    if path.suffix.lower() == ".mp3":
        cmd = [ffmpeg, "-y", "-i", str(path), "-af", filter_chain, "-c:a", "libmp3lame", "-q:a", "4", str(cleaned)]
    else:
        cmd = [ffmpeg, "-y", "-i", str(path), "-af", filter_chain, "-ar", "22050", "-ac", "1", str(cleaned)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0 and cleaned.exists() and cleaned.stat().st_size > 1024:
        cleaned.replace(path)
    return path


def _synthesize_voice_edge_tts(script: str, out_path: Path, ffmpeg: str) -> Path | None:
    """Free neural TTS fallback (Microsoft Edge voices) when ElevenLabs is unavailable."""

    if os.getenv("DISABLE_EDGE_TTS", "").strip().lower() in {"1", "true", "yes"}:
        return None
    try:
        import asyncio
        import edge_tts
    except ImportError:
        return None

    voice = os.getenv("EDGE_TTS_VOICE", DEFAULT_EDGE_TTS_VOICE).strip()
    rate = os.getenv("EDGE_TTS_RATE", DEFAULT_EDGE_TTS_RATE).strip() or DEFAULT_EDGE_TTS_RATE
    mp3_path = out_path.with_suffix(".mp3")
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    async def _render() -> None:
        communicate = edge_tts.Communicate(script, voice, rate=rate)
        await communicate.save(str(mp3_path))

    try:
        asyncio.run(_render())
    except Exception:  # noqa: BLE001
        return None

    if not mp3_path.exists() or mp3_path.stat().st_size < 1024:
        return None
    duration = _media_duration(ffmpeg, mp3_path)
    if duration is None or duration < 1.0:
        return None
    return _postprocess_voice_audio(ffmpeg, mp3_path)


def _top_up_story_visuals(
    spec: VideoSpec,
    entities,
    script: str,
    assets_dir: Path,
    media: list[Path],
    event_queries: list[str],
    *,
    fast_preview: bool = False,
) -> tuple[list[Path], str]:
    """Fetch extra Wikimedia assets when unique photos/videos are below target."""

    import story_media

    merged = list(dict.fromkeys(media))
    vcount, pcount = story_media.count_unique_visuals(merged, entities, script=script)
    need_photos = max(0, story_media.MIN_UNIQUE_PHOTOS - pcount)
    need_videos = max(0, story_media.MIN_UNIQUE_VIDEOS - vcount)
    if need_photos <= 0 and need_videos <= 0:
        return merged, ""

    if not event_queries:
        event_queries = story_media.build_script_media_queries(entities, script)

    notes: list[str] = []
    clips_dir = Path(assets_dir) / "clips"
    images_dir = Path(assets_dir) / "images"
    clips_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    try:
        import wikimedia_fetcher

        queries = wikimedia_fetcher._prioritize_queries(event_queries, entities)
        query_limit = 4 if fast_preview else 8
        fetched: list[Path] = []

        if need_videos > 0:
            for query in queries[:query_limit]:
                if story_media.count_unique_visuals(merged, entities, script=script)[0] >= story_media.MIN_UNIQUE_VIDEOS:
                    break
                for path in wikimedia_fetcher._search_videos(query, clips_dir, entities, limit=1):
                    if path not in merged and path not in fetched:
                        fetched.append(path)
                        merged.append(path)

        if need_photos > 0:
            for query in queries[:query_limit]:
                if story_media.count_unique_visuals(merged, entities, script=script)[1] >= story_media.MIN_UNIQUE_PHOTOS:
                    break
                for path in wikimedia_fetcher._search_images(query, images_dir, entities, limit=3):
                    if path not in merged and path not in fetched:
                        fetched.append(path)
                        merged.append(path)

        if fetched:
            notes.append(f"Wikimedia top-up: {len(fetched)} file(s)")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"Wikimedia top-up: {exc}")

    try:
        flags = story_media.ensure_story_flags(entities, images_dir)
        added_flags = 0
        for flag in flags:
            if flag not in merged:
                merged.append(flag)
                added_flags += 1
        if added_flags:
            notes.append(f"flags: {added_flags} country flag(s)")
    except Exception as exc:  # noqa: BLE001
        notes.append(f"flag fetch: {exc}")

    if need_videos > 0:
        try:
            import archive_fetcher

            archive_paths = archive_fetcher.fetch_story_media(
                entities,
                event_queries[:4 if fast_preview else 6],
                assets_dir,
                max_videos=min(2 if not fast_preview else 1, need_videos + 1),
                title=spec.title,
                hook=spec.hook,
            )
            added = 0
            for path in archive_paths:
                if path.suffix.lower() in VIDEO_EXTS and path not in merged:
                    merged.insert(0, path)
                    added += 1
            if added:
                notes.append(f"Archive top-up: {added} video(s)")
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Archive top-up: {exc}")

    return merged, "; ".join(notes)


def _visuals_meet_targets(
    media: list[Path],
    entities,
    *,
    script: str = "",
    assets_dir: Path | None = None,
    after_top_up: bool = False,
) -> bool:
    import story_media

    vcount, pcount = story_media.count_unique_visuals(media, entities, script=script)
    if pcount < story_media.MIN_UNIQUE_PHOTOS or vcount < story_media.MIN_UNIQUE_VIDEOS:
        return False
    if after_top_up:
        return True
    if pcount < story_media.TARGET_UNIQUE_PHOTOS or vcount < story_media.MIN_UNIQUE_VIDEOS:
        return False
    return True


def _assets_have_subject_videos(assets_dir: Path, entities, script: str) -> bool:
    import story_media

    try:
        local_clips = list((assets_dir / "clips").glob("*")) if (assets_dir / "clips").exists() else []
        archive = list((assets_dir / "archive").rglob("*")) if (assets_dir / "archive").exists() else []
        candidates = [p for p in [*local_clips, *archive] if p.is_file()]
        ranked = story_media.rank_media_paths(candidates, entities, script=script)
        return any(p.suffix.lower() in VIDEO_EXTS for p in ranked)
    except Exception:  # noqa: BLE001
        return False


def _gather_media(spec: VideoSpec, assets_dir: Path, *, fast_preview: bool = False) -> tuple[list[Path], str]:
    """Collect story-specific background media (player/team matched)."""

    import story_media

    entities = story_media.entities_from_spec(spec)
    script = str(spec.script or "")
    script_queries = story_media.build_script_media_queries(entities, script)
    event_queries = story_media.build_event_search_queries(
        entities,
        title=spec.title,
        event_title=spec.event_title,
        script=script,
    )
    headline_queries = [
        spec.title,
        spec.event_title,
        f"{entities.primary_player} {script[:80]}".strip() if entities.primary_player and script else "",
        f"{entities.primary_player} {spec.title}".strip() if entities.primary_player else "",
        spec.hook,
    ]
    merged_queries: list[str] = []
    seen_q: set[str] = set()
    for q in [*script_queries, *headline_queries, *event_queries]:
        key = (q or "").strip().lower()
        if key and key not in seen_q:
            seen_q.add(key)
            merged_queries.append(q.strip())
    event_queries = merged_queries
    beats_needed = max(12, int(TARGET_DURATION / BEAT_TARGET))

    local_clips, _ = _list_assets(assets_dir)
    try:
        import archive_fetcher

        archive_cached = archive_fetcher.list_cached_clips(assets_dir)
        archive_cached = story_media.filter_media_paths(archive_cached, entities, script=script)
        local_clips = [*local_clips, *archive_cached]
    except Exception:  # noqa: BLE001
        pass
    local_images = _list_images(assets_dir)
    local_candidates: list[Path] = []
    for path in [*local_clips, *local_images]:
        if story_media._is_trusted_fetched_media(path):
            local_candidates.append(path)
        elif "pexels-" not in str(path).lower():
            local_candidates.append(path)
        elif not story_media._is_generic_stock(path, entities, script=script):
            local_candidates.append(path)
    matched_local = story_media.filter_media_paths(local_candidates, entities, script=script)
    media: list[Path] = []
    note_parts: list[str] = []

    if matched_local:
        note_parts.append(f"{len(matched_local)} cached subject file(s)")
    if entities.has_subjects():
        subject_bits = []
        if entities.players:
            subject_bits.append("players: " + ", ".join(entities.players[:3]))
        if entities.teams:
            subject_bits.append("teams: " + ", ".join(entities.teams[:3]))
        if entities.event_context:
            subject_bits.append(f"event: {entities.event_context}")
        if entities.visual_keywords:
            subject_bits.append("visuals: " + ", ".join(entities.visual_keywords[:4]))
        note_parts.append("subjects — " + "; ".join(subject_bits))

    if not fast_preview and matched_local:
        ranked_cached = story_media.rank_media_paths(matched_local, entities, script=script)
        subject_cached, _ = story_media.partition_story_media(ranked_cached, entities, script=script)
        if subject_cached:
            seed = story_media.story_seed(spec.post_id, spec.title, spec.event_title)
            media = story_media.rotate_paths(list(subject_cached), seed)
            media = _dedupe_headline_media(media, entities, script=script)
            if not _visuals_meet_targets(media, entities, script=script, assets_dir=assets_dir):
                media, top_note = _top_up_story_visuals(
                    spec, entities, script, assets_dir, media, event_queries, fast_preview=fast_preview,
                )
                if top_note:
                    note_parts.append(top_note)
                media = story_media.rank_media_paths(media, entities, script=script)
                media = _dedupe_headline_media(media, entities, script=script)
            cached_videos = story_media.dedupe_unique_videos(
                [p for p in media if p.suffix.lower() in VIDEO_EXTS]
            )
            cached_photos = story_media.dedupe_unique_photos(
                [p for p in media if p.suffix.lower() not in VIDEO_EXTS]
            )
            note_parts.append(
                f"{len(cached_videos)} video(s), {len(cached_photos)} unique photo(s)"
                + (" — network fetch skipped" if _visuals_meet_targets(
                    media, entities, script=script, assets_dir=assets_dir, after_top_up=True,
                ) and len(cached_videos) >= 1 and len(cached_photos) >= story_media.TARGET_UNIQUE_PHOTOS else "")
            )
            return media, "; ".join(note_parts)

    if fast_preview:
        media = story_media.rank_media_paths(list(matched_local), entities, script=script)
        seed = story_media.story_seed(spec.post_id, spec.title, spec.event_title)
        media = story_media.rotate_paths(media, seed)
        media = _dedupe_headline_media(media, entities, script=script)
        if not _visuals_meet_targets(media, entities, script=script, assets_dir=assets_dir):
            media, top_note = _top_up_story_visuals(
                spec, entities, script, assets_dir, media, event_queries, fast_preview=True,
            )
            if top_note:
                note_parts.append(top_note)
            media = story_media.rank_media_paths(media, entities, script=script)
            media = _dedupe_headline_media(media, entities, script=script)
        subject_media, broll_media = story_media.partition_story_media(media, entities, script=script)
        media = list(subject_media) if subject_media else []
        u_v = story_media.dedupe_unique_videos([p for p in media if p.suffix.lower() in VIDEO_EXTS])
        u_p = story_media.dedupe_unique_photos([p for p in media if p.suffix.lower() not in VIDEO_EXTS])
        note_parts.append(f"fast preview — {len(u_v)} video(s), {len(u_p)} unique photo(s)")
        return media, "; ".join(note_parts)

    getty_fetched: list[Path] = []
    try:
        import getty_fetcher

        if getty_fetcher.have_getty_credentials():
            getty_fetched = getty_fetcher.fetch_story_media(
                entities, event_queries, assets_dir, max_videos=4, max_images=6
            )
            for path in getty_fetched:
                if path not in media:
                    media.append(path)
    except Exception as exc:  # noqa: BLE001
        note_parts.append(f"Getty error: {exc}")

    if getty_fetched:
        note_parts.append(f"{len(getty_fetched)} Getty editorial clip(s)/photo(s)")

    if entities.player_focused():
        try:
            import subject_video_fetcher

            sv = subject_video_fetcher.gather_player_story_media(
                spec,
                assets_dir,
                beats_needed=beats_needed,
                media_seed=story_media.story_seed(spec.post_id, spec.title),
                event_queries=event_queries,
            )
            note_parts.append(sv.log_line)
            for path in sv.videos:
                if path not in media:
                    media.append(path)
            for path in sv.photos:
                if path not in media:
                    media.append(path)
            for path in sv.broll:
                if path not in media:
                    media.append(path)
            if sv.broll:
                note_parts.append(
                    f"team/country b-roll: {len(sv.broll)} clip(s) (not {entities.primary_player} footage)"
                )
        except Exception as exc:  # noqa: BLE001
            note_parts.append(f"subject video search error: {exc}")
    else:
        wiki_fetched: list[Path] = []
        try:
            import wikimedia_fetcher

            wiki_fetched = wikimedia_fetcher.fetch_story_media(
                entities, event_queries, assets_dir, max_videos=8, max_images=12,
                title=spec.title, hook=spec.hook,
            )
            for path in wiki_fetched:
                if path not in media:
                    media.append(path)
        except Exception as exc:  # noqa: BLE001
            note_parts.append(f"Wikimedia error: {exc}")

        if wiki_fetched:
            vids = len([p for p in wiki_fetched if p.suffix.lower() in {".mp4", ".webm"}])
            imgs = len(wiki_fetched) - vids
            note_parts.append(f"Wikimedia: {vids} video(s), {imgs} photo(s)")

        archive_fetched: list[Path] = []
        try:
            import archive_fetcher

            archive_fetched = archive_fetcher.fetch_story_media(
                entities, event_queries, assets_dir, max_videos=beats_needed // 2,
                title=spec.title, hook=spec.hook,
            )
            for path in archive_fetched:
                if path not in media:
                    media.append(path)
        except Exception as exc:  # noqa: BLE001
            note_parts.append(f"Archive error: {exc}")

        if archive_fetched:
            note_parts.append(f"Internet Archive: {len(archive_fetched)} video(s)")

        try:
            import media_fetcher

            if media_fetcher.have_pexels_key():
                pexels_videos = media_fetcher.fetch_broll(
                    event_queries[:12],
                    assets_dir,
                    max_videos=max(6, beats_needed // 3),
                    max_photos=4,
                    videos_per_query=2,
                )
                for path in pexels_videos:
                    if path not in media:
                        media.insert(0 if path.suffix.lower() in VIDEO_EXTS else len(media), path)
                if pexels_videos:
                    pv = len([p for p in pexels_videos if p.suffix.lower() in VIDEO_EXTS])
                    note_parts.append(f"Pexels fetch: {pv} video(s)")
        except Exception as exc:  # noqa: BLE001
            note_parts.append(f"Pexels fetch: {exc}")

    # Trusted local subject files only — never treat generic Pexels or stale Archive cache as player footage.
    if entities.player_focused():
        for path in matched_local:
            if "wikimedia-subject-" in path.name and path.suffix.lower() in VIDEO_EXTS and path not in media:
                media.insert(0, path)
    else:
        for path in matched_local:
            if path.suffix.lower() in VIDEO_EXTS and path not in media:
                media.insert(0, path)
        for path in matched_local:
            if path.suffix.lower() not in VIDEO_EXTS and path not in media:
                media.append(path)

    if not entities.player_focused():
        video_paths = [p for p in media if p.suffix.lower() in VIDEO_EXTS]
        if len(video_paths) < 1:
            try:
                import archive_fetcher

                extra_archive = archive_fetcher.fetch_story_media(
                    entities, event_queries, assets_dir, max_videos=6,
                    title=spec.title, hook=spec.hook,
                )
                for path in extra_archive:
                    if path.suffix.lower() in VIDEO_EXTS and path not in media:
                        media.insert(0, path)
            except Exception as exc:  # noqa: BLE001
                note_parts.append(f"Archive video retry: {exc}")

        video_paths = [p for p in media if p.suffix.lower() in VIDEO_EXTS]
        if len(video_paths) < 1:
            try:
                import media_fetcher

                if media_fetcher.have_pexels_key():
                    pexels_videos = media_fetcher.fetch_broll(
                        event_queries[:12], assets_dir,
                        max_videos=max(6, beats_needed // 3), max_photos=0, videos_per_query=2,
                    )
                    for path in pexels_videos:
                        if path.suffix.lower() in VIDEO_EXTS and path not in media:
                            media.insert(0, path)
            except Exception as exc:  # noqa: BLE001
                note_parts.append(f"Pexels video fallback: {exc}")

        video_paths = [p for p in media if p.suffix.lower() in VIDEO_EXTS]
        if len(video_paths) < 1:
            ranked_clips = story_media.rank_media_paths(
                [p for p in local_clips if p.suffix.lower() in VIDEO_EXTS and p.exists()],
                entities,
                script=script,
            )
            for path in ranked_clips[:3]:
                if path not in media:
                    media.insert(0, path)

    media = story_media.rank_media_paths(media, entities, script=script)
    seed = story_media.story_seed(spec.post_id, spec.title, spec.event_title)
    media = story_media.rotate_paths(media, seed)
    media = _dedupe_headline_media(media, entities, script=script)
    subject_media, broll_media = story_media.partition_story_media(media, entities, script=script)
    if subject_media:
        media = list(subject_media)
    elif entities.has_subjects():
        note_parts.append("no subject-matched soccer visuals — blocked unrelated filler")
        media = []
    elif broll_media:
        media = broll_media[:3]
        note_parts.append("subject photos/video scarce — limited stadium b-roll only")

    if entities.player_focused() and not media:
        note_parts.append(
            f"no recent {entities.primary_player} media found — using cinematic background"
        )
    elif not media:
        note_parts.append(
            "cinematic generated background — no recent subject-matched videos/photos found"
        )
    return media, "; ".join(note_parts)


def _media_queries(spec: VideoSpec) -> list[str]:
    import story_media

    entities = story_media.entities_from_spec(spec)
    return story_media.build_script_media_queries(entities, str(spec.script or ""))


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
    beat_target: float = BEAT_TARGET,
    beat_max: float = BEAT_MAX,
) -> list[dict]:
    """Plan fast football-edit beats: a new visual every beat (<= beat_max).

    Returns ordered beats of kind hook/caption/score/end, each with a short
    on-screen text and a duration. The voiceover (if any) sets the total length.
    Beat speed comes from the music category (faster for shock/world cup).
    """

    import math

    chunks = _caption_pages(script) if script else [c for c in captions if c]
    if not chunks:
        chunks = [hook]

    if voice_seconds and voice_seconds > 1:
        total = voice_seconds
    else:
        total = TARGET_DURATION

    num_beats = max(8, int(round(total / beat_target)))
    if total / num_beats > beat_max:
        num_beats = int(math.ceil(total / beat_max))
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
        if not chunks:
            break
        # Each caption chunk appears once; avoid repeating the same line across beats.
        idx = min(j, len(chunks) - 1)
        beats[pos]["text"] = chunks[idx]
    if beats:
        drift = round(total - sum(b["duration"] for b in beats), 3)
        beats[-1]["duration"] = round(beats[-1]["duration"] + drift, 3)
    return beats


def _rescale_beats(beats: list[dict], target_total: float) -> list[dict]:
    """Stretch/shrink beat durations so video length matches voiceover exactly."""

    if not beats or target_total <= 0:
        return beats
    current = sum(float(b["duration"]) for b in beats)
    if current <= 0 or abs(current - target_total) < 0.05:
        return beats
    scale = target_total / current
    for beat in beats:
        beat["duration"] = round(float(beat["duration"]) * scale, 3)
    drift = round(target_total - sum(float(b["duration"]) for b in beats), 3)
    beats[-1]["duration"] = round(float(beats[-1]["duration"]) + drift, 3)
    return beats


_CAPTION_SKIP_PHRASES = (
    "world cup nights like this do not need full match footage",
    "the story, the stakes, and the reaction are enough",
    "another line in an incredible career",
    "another reason this world cup is unmissable",
    "when mbappé steps up",
    "when mbappe steps up",
    "that is world cup football",
    "it is the kind of soccer headline that spreads fast",
    "is the name on everyone's lips",
    "is the name on everyones lips",
    "on the world cup stage",
    "every pass, every run",
    "whole planet is watching",
    "like and subscribe for more short stories",
)


def _caption_pages(script: str, words_per_page: int = 10) -> list[str]:
    """Split voiceover into readable on-screen caption beats (sentences, not random chunks)."""

    del words_per_page  # legacy arg; sentence-based pacing instead
    text = _sanitize_narration(script or "")
    if not text:
        return []

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    pages: list[str] = []
    for sentence in sentences:
        lower = sentence.lower()
        if any(phrase in lower for phrase in _CAPTION_SKIP_PHRASES):
            continue
        words = sentence.split()
        if len(words) <= 14:
            pages.append(sentence)
            continue
        for i in range(0, len(words), 12):
            chunk = " ".join(words[i : i + 12]).strip(" ,;")
            if chunk and len(chunk.split()) >= 4:
                pages.append(chunk)

    if pages:
        return pages[:8]

    words = text.split()
    return [" ".join(words[i : i + 10]) for i in range(0, len(words), 10)][:8]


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
        follow = "Like & subscribe"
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


def _prepare_scene_renders(
    spec: VideoSpec,
    beats: list[dict],
    backgrounds: list[Path],
    tmp: Path,
) -> list[dict]:
    """For each beat, choose a background (rotating footage/photo) and a
    transparent text overlay (hook/caption/score/end). With no media, fall back
    to opaque generated frames so it still works offline.

    Every render uses a unique photo when photos are available; at least one
    beat always uses a video clip when any clip exists.
    """

    import story_media

    entities = story_media.entities_from_spec(spec)
    script = str(spec.script or "")
    media = [b for b in backgrounds if b.exists()]
    media = story_media.filter_story_visuals(media, entities, script=script)
    videos, photos = story_media.prepare_subject_visuals(
        media, entities, script=script,
        min_photos=story_media.MIN_UNIQUE_PHOTOS,
        max_videos=story_media.TARGET_UNIQUE_VIDEOS,
    )
    seed = story_media.story_seed(spec.post_id, spec.title, spec.hook)
    videos = story_media.rotate_paths(videos, seed)
    photos = story_media.rotate_paths(photos, seed // 7 or seed)
    assignments = _assign_beat_backgrounds(len(beats), videos, photos, seed=seed)
    renders: list[dict] = []

    for index, beat in enumerate(beats):
        kind = beat["kind"]
        duration = beat["duration"]

        if not assignments or index >= len(assignments):
            bg = tmp / f"scene_{index:04d}.png"
            _render_scene(spec, beat, index).save(bg)
            renders.append({"bg": bg, "is_video": False, "overlay": None, "duration": duration, "seek": 0.0})
            continue

        source, seek, is_video = assignments[index]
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
                "is_video": is_video,
                "overlay": overlay,
                "duration": duration,
                "seek": seek,
            }
        )
    return renders


def _dedupe_headline_media(
    media: list[Path], entities, *, script: str = ""
) -> list[Path]:
    """Keep script-relevant files only; never return duplicate paths."""

    import story_media

    kept: list[Path] = []
    seen: set[str] = set()
    for path in media:
        key = str(path.resolve())
        if key in seen:
            continue
        if not story_media.is_story_visual(path, entities, script=script):
            continue
        seen.add(key)
        kept.append(path)

    videos = [p for p in kept if p.suffix.lower() in VIDEO_EXTS]
    photos = story_media.dedupe_unique_photos(
        [p for p in kept if p.suffix.lower() not in VIDEO_EXTS]
    )
    return [*videos, *photos]


def _assign_beat_backgrounds(
    num_beats: int,
    videos: list[Path],
    photos: list[Path],
    *,
    seed: int = 0,
) -> list[tuple[Path, float, bool]]:
    """Assign backgrounds: 3–4 unique photos, 1–2 videos when available, then round-robin."""

    import story_media

    video_pool = story_media.rotate_paths(
        story_media.dedupe_unique_videos(list(dict.fromkeys(videos))),
        seed,
    )[: story_media.TARGET_UNIQUE_VIDEOS]
    photo_pool = story_media.rotate_paths(
        story_media.dedupe_unique_photos(list(dict.fromkeys(photos))),
        seed // 5 or seed,
    )[: story_media.TARGET_UNIQUE_PHOTOS]
    if not video_pool and not photo_pool:
        return []

    unique_pass: list[tuple[Path, float, bool]] = [
        (path, 0.0, False) for path in photo_pool
    ]
    for video_index, path in enumerate(video_pool):
        insert_at = min(len(unique_pass), (video_index + 1) * 3)
        unique_pass.insert(insert_at, (path, 2.0 + video_index * 5.0, True))

    assignments: list[tuple[Path, float, bool]] = []
    for index in range(num_beats):
        if index < len(unique_pass):
            assignments.append(unique_pass[index])
            continue
        if not photo_pool:
            break
        photo_index = (index - len(unique_pass)) % len(photo_pool)
        assignments.append((photo_pool[photo_index], 0.0, False))

    return assignments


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
    follow = "Like & subscribe"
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

_ELEVENLABS_QUOTA_FLAG = Path("data") / "elevenlabs-quota-until.txt"
_ELEVENLABS_QUOTA_COOLDOWN_HOURS = int(os.getenv("ELEVENLABS_QUOTA_COOLDOWN_HOURS", "24"))


def _prefer_edge_tts() -> bool:
    return os.getenv("PREFER_EDGE_TTS", "").strip().lower() in {"1", "true", "yes", "on"}


def _elevenlabs_quota_paused() -> bool:
    if not _ELEVENLABS_QUOTA_FLAG.exists():
        return False
    try:
        return time.time() < float(_ELEVENLABS_QUOTA_FLAG.read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        return False


def _mark_elevenlabs_quota_paused() -> None:
    until = time.time() + _ELEVENLABS_QUOTA_COOLDOWN_HOURS * 3600
    _ELEVENLABS_QUOTA_FLAG.parent.mkdir(parents=True, exist_ok=True)
    _ELEVENLABS_QUOTA_FLAG.write_text(str(until), encoding="utf-8")


def _synthesize_voice_elevenlabs(script: str, out_path: Path, ffmpeg: str) -> Path | None:
    """Synthesize narration via ElevenLabs (Adam by default). Chunks long scripts."""

    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        return None
    voice_id = os.getenv("ELEVENLABS_VOICE_ID", DEFAULT_ELEVENLABS_VOICE_ID).strip()
    model = os.getenv("ELEVENLABS_MODEL", DEFAULT_ELEVENLABS_MODEL).strip()
    mp3_path = out_path.with_suffix(".mp3")
    mp3_path.parent.mkdir(parents=True, exist_ok=True)

    chunks = _elevenlabs_chunks(script)
    rendered: list[Path] = []
    for index, chunk in enumerate(chunks):
        part = mp3_path if len(chunks) == 1 else mp3_path.with_name(f"{mp3_path.stem}_{index:02d}.mp3")
        result = _elevenlabs_request(chunk, part, voice_id=voice_id, model=model, api_key=key, ffmpeg=ffmpeg)
        if result is None:
            return None
        rendered.append(result)

    if len(rendered) == 1:
        return rendered[0]
    return _concat_mp3_files(rendered, mp3_path, ffmpeg)


def _elevenlabs_chunks(script: str, max_chars: int = 2500) -> list[str]:
    text = (script or "").strip()
    if len(text) <= max_chars:
        return [text]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        candidate = f"{current} {sentence}".strip()
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)
    return chunks or [text[:max_chars]]


def _elevenlabs_request(
    text: str,
    mp3_path: Path,
    *,
    voice_id: str,
    model: str,
    api_key: str,
    ffmpeg: str,
) -> Path | None:
    try:
        import requests

        resp = requests.post(
            f"{ELEVENLABS_TTS_URL}/{voice_id}",
            headers={"xi-api-key": api_key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
            params={"output_format": "mp3_44100_128"},
            json={
                "text": text,
                "model_id": model,
                "voice_settings": {"stability": 0.52, "similarity_boost": 0.72, "use_speaker_boost": True},
            },
            timeout=120,
        )
    except Exception:  # noqa: BLE001
        return None

    if resp.status_code != 200 or not resp.content:
        detail = ""
        try:
            detail = str(resp.json().get("detail", ""))
        except Exception:  # noqa: BLE001
            detail = resp.text[:160]
        if "quota_exceeded" in detail.lower() or resp.status_code == 401:
            _mark_elevenlabs_quota_paused()
            print(
                "ElevenLabs quota exceeded for this narration chunk. "
                "Trying Edge TTS neural fallback."
            )
        else:
            print(f"ElevenLabs TTS failed (HTTP {resp.status_code}). Trying Edge TTS fallback.")
        return None

    mp3_path.write_bytes(resp.content)
    if mp3_path.stat().st_size < 1024:
        return None
    return _postprocess_voice_audio(ffmpeg, mp3_path)


def _concat_mp3_files(parts: list[Path], out_path: Path, ffmpeg: str) -> Path | None:
    if not parts:
        return None
    if len(parts) == 1:
        return _postprocess_voice_audio(ffmpeg, parts[0])
    if len(parts) == 2:
        cmd = [
            ffmpeg, "-y", "-i", str(parts[0]), "-i", str(parts[1]),
            "-filter_complex", "[0:a][1:a]acrossfade=d=0.04:o=1[a]",
            "-map", "[a]", "-c:a", "libmp3lame", "-q:a", "4", str(out_path),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and out_path.exists():
            return _postprocess_voice_audio(ffmpeg, out_path)
    list_file = out_path.with_suffix(".txt")
    list_file.write_text("\n".join(f"file '{p.as_posix()}'" for p in parts), encoding="utf-8")
    cmd = [
        ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-af", "silenceremove=stop_periods=-1:stop_duration=0.2:stop_threshold=-42dB:detection=peak",
        "-c:a", "libmp3lame", "-q:a", "4", str(out_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0 or not out_path.exists():
        return None
    return _postprocess_voice_audio(ffmpeg, out_path)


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
    return _postprocess_voice_audio(ffmpeg, wav_path)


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
    *,
    total_duration: float | None = None,
) -> None:
    """Build one clip per scene (footage/photo/card + optional caption overlay),
    concatenate them, then mux the audio."""

    base = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1,fps={FPS}"
    scene_files: list[Path] = []
    for index, render in enumerate(scene_renders):
        scene_file = tmp / f"clip_{index:04d}.mp4"
        duration = max(0.5, float(render["duration"]))
        frames = max(1, int(duration * FPS))
        cmd = [ffmpeg, "-y"]
        seek = float(render.get("seek") or 0.0)
        if render["is_video"]:
            if seek > 0:
                cmd += ["-ss", f"{seek:.2f}"]
            cmd += ["-stream_loop", "-1", "-i", str(render["bg"])]
            vfilter = base
        else:
            cmd += ["-loop", "1", "-i", str(render["bg"])]
            variant = int(float(render.get("seek") or 0.0))
            zoom_rate = 0.0007 + (variant % 3) * 0.00015
            max_zoom = 1.10 + (variant % 2) * 0.04
            pan_x = "iw/2-(iw/zoom/2)" if variant % 2 == 0 else f"iw/zoom/2+on*{zoom_rate * 8:.4f}"
            vfilter = (
                f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase,"
                f"crop={WIDTH * 2}:{HEIGHT * 2},"
                f"zoompan=z='min(1.0+{zoom_rate}*on,{max_zoom})':x='{pan_x}':y='ih/2-(ih/zoom/2)':"
                f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}"
            )

        overlay = render.get("overlay")
        if overlay:
            cmd += ["-i", str(overlay)]
            filt = f"[0:v]{vfilter}[bg];[bg][1:v]overlay=0:0:format=auto,format=yuv420p[v]"
        else:
            filt = f"[0:v]{vfilter},format=yuv420p[v]"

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
        cmd += ["-map", "1:a:0", "-c:a", "aac"]
    duration_cap = total_duration or (sum(float(r["duration"]) for r in scene_renders) if scene_renders else None)
    if duration_cap:
        cmd += ["-t", f"{duration_cap}"]
    elif audio_path and audio_path.exists():
        cmd += ["-shortest"]
    cmd += ["-movflags", "+faststart", str(output)]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise VideoDependencyError(
            "FFmpeg failed to concatenate scenes.\n" + result.stderr.strip()[-800:] + "\n\n" + INSTALL_HINT
        )


# ---------------------------------------------------------------------------
# Assets + utilities
# ---------------------------------------------------------------------------


def _music_volume(has_voice: bool) -> float:
    """Background music volume; ducked under voiceover (voice stays at 100%)."""

    return music.music_volume() if has_voice else max(0.30, music.music_volume() * 2)


def _list_images(assets_dir: Path) -> list[Path]:
    images: list[Path] = []
    images_dir = assets_dir / "images"
    if images_dir.exists():
        for ext in ("*.jpg", "*.jpeg", "*.png", "*.webp"):
            images.extend(sorted(images_dir.glob(ext)))
    return images


def _valid_video_file(path: Path, *, min_bytes: int = 50_000) -> bool:
    """Skip corrupt/rate-limited download stubs masquerading as clips."""

    try:
        if not path.exists() or not path.is_file():
            return False
        if path.stat().st_size < min_bytes:
            return False
    except OSError:
        return False
    return True


def _list_assets(assets_dir: Path) -> tuple[list[Path], list[Path]]:
    clips: list[Path] = []
    music: list[Path] = []
    clips_dir = assets_dir / "clips"
    music_dir = assets_dir / "music"
    if clips_dir.exists():
        for ext in ("*.mp4", "*.mov", "*.webm", "*.mkv"):
            clips.extend(p for p in sorted(clips_dir.glob(ext)) if _valid_video_file(p))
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
