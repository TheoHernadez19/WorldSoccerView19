"""Marco — short script narrator. Writes and self-corrects the exact voiceover for each short."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AGENT_NAME = "Marco"
AGENT_ID = "script_writer"
AGENT_VERSION = "2"
LOG_PATH = Path("data") / "script-agent.log"
VOICEOVER_OUTRO = "Like and subscribe for more short stories with WorldSoccerView."
MIN_FINAL_WORDS = 30
MAX_CORRECTION_ATTEMPTS = 4


@dataclass
class ScriptResult:
    agent: str = AGENT_NAME
    agent_id: str = AGENT_ID
    post_id: str = ""
    title: str = ""
    script: str = ""
    word_count: int = 0
    passed: bool = False
    issues: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Marco:
    """Marco composes the exact spoken script and fixes weak or incomplete drafts."""

    name = AGENT_NAME
    agent_id = AGENT_ID
    version = AGENT_VERSION

    def compose_spoken_script(self, spec, *, story_fact: str = "", variant: int = 0) -> str:
        from video_generator import (
            MAX_NARRATION_WORDS,
            _normalize_for_tts,
            _sanitize_narration,
            _spoken_hook,
            _trim_words,
            _varied_player_intro,
        )
        import story_media

        raw_body = (story_fact or spec.script or spec.title or "").strip()
        base = _sanitize_narration(raw_body.rstrip("."))
        base = re.sub(r"\s*Follow World Soccer View[^.]*\.?\s*$", "", base, flags=re.IGNORECASE)
        base = re.sub(r"\s*Like and subscribe[^.]*\.?\s*$", "", base, flags=re.IGNORECASE).strip()

        entities = story_media.extract_story_entities(
            title=spec.title,
            event_title=spec.event_title,
            hook=spec.hook,
            script=base,
            hashtags=spec.hashtags,
            home_team=spec.home_team,
            away_team=spec.away_team,
        )
        player = entities.primary_player
        headline = (spec.title or spec.event_title or spec.hook).strip()
        seed = story_media.story_seed(spec.post_id, spec.title, spec.hook) + variant * 11
        text_lower = f"{headline} {base}".lower()

        hook_spoken = _spoken_hook(spec.hook or "", player=player or "")
        if player and any(w in text_lower for w in ("injury", "injured", "ruled out", " out ", "miss ", "doubt", "absent")):
            injury_openers = [
                f"Bad news for {player} fans",
                f"{player} will not be involved in this one",
                f"This is a setback for {player} and Brazil" if "brazil" in text_lower else f"This is a setback for {player}",
                f"{player.split()[-1]} is out, and the timing could not be worse",
            ]
            opener = injury_openers[seed % len(injury_openers)]
        elif hook_spoken and hook_spoken.lower() not in base.lower()[:80]:
            opener = hook_spoken.rstrip(".")
        elif player:
            opener = _varied_player_intro(player, headline, seed).rstrip(".")
        elif "world cup" in text_lower:
            openers = [
                "The World Cup just dropped another headline fans cannot ignore",
                "This World Cup story is blowing up timelines right now",
                "Another World Cup moment is dominating the conversation",
                "World Cup drama just took another turn",
            ]
            opener = openers[seed % len(openers)]
        else:
            openers = [
                "Football fans are all over this story right now",
                "This soccer headline is moving fast",
                "The football world is reacting to this one",
            ]
            opener = openers[seed % len(openers)]

        body = base.rstrip(".")
        if headline and headline.lower() in body.lower():
            body = re.sub(re.escape(headline), "", body, flags=re.IGNORECASE).strip(" .")

        bridges = [
            "Moments like this are why the World Cup hits different",
            "Fans will be talking about this one for a while",
            "The debate around this call is only getting louder",
            "This is exactly the kind of story short-form soccer was built for",
        ]
        if "masterclass" in text_lower or "history" in text_lower:
            bridges.insert(0, "When history gets rewritten, nights like this are why")
        if any(w in text_lower for w in ("injury", "ruled out", " out ")):
            bridges.insert(0, "Fitness updates like this can reshape an entire tournament run")

        bridge = bridges[seed % len(bridges)]
        outro_words = len(VOICEOVER_OUTRO.split()) + 1
        core_limit = max(24, MAX_NARRATION_WORDS - outro_words)
        core = ". ".join(p.rstrip(".") for p in [opener, body, bridge] if p).strip()
        core = _trim_words(_normalize_for_tts(core), core_limit).rstrip(".")
        narration = f"{core}. {VOICEOVER_OUTRO}" if core else VOICEOVER_OUTRO
        if not narration.endswith("."):
            narration += "."
        return narration

    def validate_script(self, script: str) -> list[str]:
        issues: list[str] = []
        word_count = len((script or "").split())
        if word_count < MIN_FINAL_WORDS:
            issues.append(f"script only {word_count} words")
        if VOICEOVER_OUTRO.lower() not in (script or "").lower():
            issues.append("missing subscribe outro")
        return issues

    def is_final_script(self, script: str) -> bool:
        return not self.validate_script(script)

    def _apply_script_fixes(self, script: str, issues: list[str]) -> tuple[str, list[str]]:
        fixes: list[str] = []
        text = (script or "").strip()

        if "missing subscribe outro" in issues and VOICEOVER_OUTRO.lower() not in text.lower():
            text = f"{text.rstrip('.')}. {VOICEOVER_OUTRO}"
            fixes.append("appended subscribe outro")

        if any("script only" in issue for issue in issues) and len(text.split()) < MIN_FINAL_WORDS:
            text = f"{text.rstrip('.')}. This is the story football fans are sharing everywhere right now"
            fixes.append("expanded short body")

        return text, fixes

    def write_post_script(self, post: dict[str, Any]) -> ScriptResult:
        import approval as ap
        from video_generator import _caption_pages, sanitize_video_text

        spec = ap.post_to_video_spec(post)
        post_id = str(post.get("id", spec.post_id))
        title = str(post.get("event_title") or spec.title or post_id)

        existing = str(ap.public_field(post, "script", "") or "").strip()
        if ap.public_field(post, "spoken_script_ready", False) and self.is_final_script(existing):
            return ScriptResult(
                post_id=post_id,
                title=title,
                script=existing,
                word_count=len(existing.split()),
                passed=True,
            )

        corrections: list[str] = []
        script = ""
        issues: list[str] = ["initial"]

        for attempt in range(MAX_CORRECTION_ATTEMPTS):
            story_fact = _story_fact(post, spec, attempt=attempt, ignore_script=True)
            if story_fact and attempt > 0:
                corrections.append(f"enriched story fact (attempt {attempt + 1})")
            script = self.compose_spoken_script(spec, story_fact=story_fact, variant=attempt)
            issues = self.validate_script(script)
            if not issues:
                break
            script, fixes = self._apply_script_fixes(script, issues)
            corrections.extend(fixes)
            issues = self.validate_script(script)
            if not issues:
                corrections.append(f"self-corrected on attempt {attempt + 1}")
                break

        word_count = len(script.split())
        passed = not issues

        ap.set_public_field(post, "script", script)
        ap.set_public_field(post, "spoken_script_ready", True)
        captions = [sanitize_video_text(c) for c in _caption_pages(script) if sanitize_video_text(c)]
        ap.set_public_field(post, "captions", captions)

        result = ScriptResult(
            post_id=post_id,
            title=title,
            script=script,
            word_count=word_count,
            passed=passed,
            issues=issues,
            corrections=corrections,
        )
        _log_result(result)
        return result

    def ensure_for_generation(self, spec, post: dict[str, Any] | None = None) -> str:
        if post is not None:
            result = self.write_post_script(post)
            if not result.passed:
                detail = "; ".join(result.issues) or "script failed validation"
                tried = ", ".join(result.corrections) or "no corrections helped"
                raise ScriptError(
                    f"{AGENT_NAME} blocked {spec.post_id or spec.title}: {detail} [{tried}]"
                )
            spec.script = result.script
            return result.script

        if self.is_final_script(spec.script):
            return spec.script.strip()

        script = self.compose_spoken_script(spec)
        issues = self.validate_script(script)
        corrections: list[str] = []
        if issues:
            script, fixes = self._apply_script_fixes(script, issues)
            corrections.extend(fixes)
        spec.script = script
        _log_result(ScriptResult(
            post_id=str(spec.post_id),
            title=str(spec.title or spec.event_title),
            script=script,
            word_count=len(script.split()),
            passed=not self.validate_script(script),
            corrections=corrections,
        ))
        return script


class ScriptError(RuntimeError):
    """Raised when Marco cannot produce a valid spoken script after self-correction."""


ScriptAgent = Marco


def _story_fact(post: dict[str, Any], spec, *, attempt: int = 0, ignore_script: bool = False) -> str:
    import approval as ap

    script = str(ap.public_field(post, "script", "") or "").strip()
    if (
        not ignore_script
        and attempt == 0
        and len(script.split()) >= 15
        and not _looks_like_headline_only(script, spec)
        and "like and subscribe" not in script.lower()
    ):
        return ""

    parts: list[str] = []
    for key in ("what_happened", "why_people_care"):
        value = str(ap.review_field(post, key, "") or "").strip()
        if value and value not in parts:
            parts.append(value)

    caption = str(ap.public_field(post, "caption", "") or "").strip().rstrip(".")
    if caption.endswith("..."):
        caption = caption[:-3].strip()
    if caption and len(caption.split()) >= 8 and caption not in parts:
        parts.append(caption)

    if attempt >= 2 and spec.title:
        parts.append(str(spec.title).strip())

    summary = str(post.get("summary", "") or "").strip()
    if summary and summary not in parts:
        parts.append(summary)

    if not parts:
        return ""
    return " ".join(parts[: 1 + attempt])


def _looks_like_headline_only(script: str, spec) -> bool:
    headline = (spec.title or spec.event_title or "").strip().lower()
    if not headline:
        return False
    normalized = script.lower().strip(" .")
    return normalized == headline or normalized.startswith(headline[: min(40, len(headline))])


def _log_result(result: ScriptResult) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc")
    status = "OK" if result.passed else "WARN"
    line = f"[{stamp}] {AGENT_NAME} {status} {result.post_id} words={result.word_count}"
    if result.corrections:
        line += f" corrected=[{'; '.join(result.corrections)}]"
    if result.issues:
        line += f" issues={'; '.join(result.issues)}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def script_agent_enabled() -> bool:
    return os.getenv("SCRIPT_AGENT_ENFORCE", "1").strip().lower() not in {"0", "false", "no", "off"}


def print_script_result(result: ScriptResult) -> None:
    status = "OK" if result.passed else "WARN"
    print(f"  {status:4} {result.post_id}: {result.title[:60]}")
    print(f"       {result.word_count} words — {result.script[:120]}...")
    if result.corrections:
        print(f"       corrected: {'; '.join(result.corrections)}")


def print_scripts_report(results: list[ScriptResult]) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc")
    passed = all(r.passed for r in results)
    print(f"[{stamp}] {AGENT_NAME} passed={passed} scripts={len(results)}")
    for result in results:
        print_script_result(result)
