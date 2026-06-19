"""YouTube Shorts content generation helpers for World Soccer View."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests


CONTENT_ANGLES = {
    "Analysis",
    "Storytelling",
    "Breaking News",
    "Tactical Breakdown",
    "Player Spotlight",
    "Controversy",
    "Historical Comparison",
    "Underdog Story",
}

POSTING_RECOMMENDATIONS = {
    "Post Immediately",
    "Post Today",
    "Monitor",
    "Skip",
}


@dataclass
class StorySource:
    """A normalized article/search result used as input for content generation."""

    title: str
    url: str
    source: str = ""
    published_at: str = ""
    summary: str = ""
    query: str = ""
    tags: list[str] = field(default_factory=list)
    score_hint: float = 0.0


@dataclass
class ContentOpportunity:
    """A complete short-form content opportunity package."""

    opportunity_score: float
    event_title: str
    source_links: list[str]
    what_happened: str
    why_people_care: str
    viral_potential: str
    copyright_risk: str
    copyright_risk_notes: str
    best_content_angle: str
    hooks: list[str]
    voiceover_script: str
    title: str
    caption: str
    hashtags: list[str]
    posting_recommendation: str
    best_opportunity_reason: str = ""


class ContentGenerator:
    """Generate Shorts-ready opportunities using OpenAI when configured.

    The fallback generator keeps the project runnable without an OpenAI key.
    """

    def __init__(
        self,
        openai_api_key: str | None = None,
        model: str | None = None,
        timeout_seconds: int = 60,
    ) -> None:
        self.openai_api_key = openai_api_key or os.getenv("OPENAI_API_KEY")
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.timeout_seconds = timeout_seconds

    def generate(
        self,
        stories: list[StorySource],
        max_opportunities: int = 8,
    ) -> list[ContentOpportunity]:
        """Generate content opportunities from ranked source stories."""

        if not stories:
            return []

        selected = stories[: max(1, max_opportunities * 2)]
        if self.openai_api_key:
            try:
                return self._generate_with_openai(selected, max_opportunities)
            except Exception as exc:  # noqa: BLE001 - fallback is intentional.
                print(f"OpenAI generation failed, using fallback templates: {exc}")

        return [
            self._fallback_opportunity(story, idx + 1)
            for idx, story in enumerate(selected[:max_opportunities])
        ]

    def _generate_with_openai(
        self,
        stories: list[StorySource],
        max_opportunities: int,
    ) -> list[ContentOpportunity]:
        payload = {
            "model": self.model,
            "temperature": 0.4,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an elite soccer content scout for World Soccer View. "
                        "Find viral short-form opportunities that can be transformed "
                        "through commentary, storytelling, education, analysis, or opinion. "
                        "Avoid recommending direct reposts of copyrighted match footage. "
                        "Write like a real soccer creator, not a report bot."
                    ),
                },
                {
                    "role": "user",
                    "content": self._build_prompt(stories, max_opportunities),
                },
            ],
        }

        response = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.openai_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        raw = json.loads(content)
        items = raw.get("opportunities", raw if isinstance(raw, list) else [])

        opportunities = [
            self._coerce_opportunity(item)
            for item in items[:max_opportunities]
            if isinstance(item, dict)
        ]
        if not opportunities:
            raise ValueError("OpenAI returned no opportunities")
        return opportunities

    def _build_prompt(self, stories: list[StorySource], max_opportunities: int) -> str:
        story_payload = [asdict(story) for story in stories]
        return (
            "Create complete viral soccer short-form content opportunities from these "
            f"last-24-hours source stories. Return exactly JSON with key 'opportunities' "
            f"containing up to {max_opportunities} items. Each item must have keys: "
            "opportunity_score number 1-10, event_title, source_links array, "
            "what_happened, why_people_care, viral_potential, copyright_risk Low/Medium/High, "
            "copyright_risk_notes, best_content_angle one of "
            f"{sorted(CONTENT_ANGLES)}, hooks array of 3 hooks under 10 seconds, "
            "voiceover_script complete 30 second script optimized for retention, title, "
            "caption, hashtags array of 10, posting_recommendation one of "
            f"{sorted(POSTING_RECOMMENDATIONS)}. "
            "HOOK RULES: each of the 3 hooks must be unique, story-specific, and written "
            "like a viral YouTube Short (often ALL CAPS, 3-8 words, dramatic). Never use "
            "generic hooks like 'This soccer story is moving fast' or 'Do not miss this'. "
            "CAPTION RULES: write like a human posting on YouTube/TikTok — conversational, "
            "1-2 short sentences, reaction or context. Never end with 'What is your take?' "
            "or ask generic engagement bait. Never paste the headline alone as the caption. "
            "SCRIPT RULES: sound like spoken narration, not a report template. "
            "Never open with 'X is the name on everyone's lips' or any repeated template. "
            "Each voiceover_script must open differently. "
            "End every voiceover_script with: Like and subscribe for more short stories with WorldSoccerView. "
            "Prioritize World Cup emotional stories, "
            "fights, mistakes, celebrations, underdogs, unusual moments, transfer controversies, "
            "international soccer, Premier League, Champions League, La Liga, Bundesliga, "
            "Serie A, and MLS. Prefer low copyright approaches: photos, stats, maps, old clips, "
            "graphics, and voiceover. Sources:\n"
            f"{json.dumps(story_payload, ensure_ascii=True, indent=2)}"
        )

    def _coerce_opportunity(self, item: dict[str, Any]) -> ContentOpportunity:
        copyright_risk = _title_case_choice(item.get("copyright_risk"), {"Low", "Medium", "High"}, "Medium")
        angle = _title_case_choice(item.get("best_content_angle"), CONTENT_ANGLES, "Storytelling")
        recommendation = _title_case_choice(
            item.get("posting_recommendation"),
            POSTING_RECOMMENDATIONS,
            "Post Today",
        )
        hashtags = _clean_hashtags(item.get("hashtags", []))
        hooks = _clean_list(item.get("hooks", []), limit=3)
        hooks = _sanitize_hooks(hooks, str(item.get("event_title", "")))

        return ContentOpportunity(
            opportunity_score=_bounded_float(item.get("opportunity_score"), 1.0, 10.0, 6.0),
            event_title=str(item.get("event_title", "Untitled soccer opportunity")).strip(),
            source_links=_clean_links(item.get("source_links", [])),
            what_happened=str(item.get("what_happened", "")).strip(),
            why_people_care=str(item.get("why_people_care", "")).strip(),
            viral_potential=str(item.get("viral_potential", "")).strip(),
            copyright_risk=copyright_risk,
            copyright_risk_notes=str(item.get("copyright_risk_notes", "")).strip(),
            best_content_angle=angle,
            hooks=hooks[:3],
            voiceover_script=_sanitize_script(
                str(item.get("voiceover_script", "")).strip(),
                str(item.get("event_title", item.get("title", ""))).strip(),
            ),
            title=str(item.get("title", item.get("event_title", ""))).strip(),
            caption=_sanitize_caption(
                str(item.get("caption", "")).strip(),
                str(item.get("event_title", item.get("title", ""))).strip(),
            ),
            hashtags=hashtags[:10],
            posting_recommendation=recommendation,
        )

    def _fallback_opportunity(self, story: StorySource, rank: int) -> ContentOpportunity:
        score = _bounded_float(story.score_hint or (8.5 - rank * 0.35), 1.0, 10.0, 6.5)
        lowered = f"{story.title} {story.summary}".lower()
        angle = _infer_angle(lowered)
        risk = "Low" if angle in {"Breaking News", "Analysis", "Player Spotlight"} else "Medium"
        recommendation = "Post Immediately" if score >= 8.5 else "Post Today" if score >= 7 else "Monitor"
        title = _short_title(story.title)
        hashtags = _hashtags_for_story(lowered)
        what = story.summary or f"Reporting broke on: {story.title}."
        why = _fallback_why_people_care(story, angle)
        hooks = _fallback_hooks(story, angle)
        voiceover = _fallback_voiceover(story, angle, title, what)
        caption = _fallback_caption(story, angle, title, what)

        return ContentOpportunity(
            opportunity_score=round(score, 1),
            event_title=title,
            source_links=[story.url],
            what_happened=what,
            why_people_care=why,
            viral_potential=(
                "Strong short-form angle: headline + stills + voiceover, no match footage needed."
            ),
            copyright_risk=risk,
            copyright_risk_notes=(
                "Avoid match footage unless licensed. Use original graphics, stills, and commentary."
            ),
            best_content_angle=angle,
            hooks=hooks,
            voiceover_script=voiceover,
            title=title,
            caption=caption,
            hashtags=hashtags,
            posting_recommendation=recommendation,
        )


def save_outputs(
    opportunities: list[ContentOpportunity],
    output_dir: str | Path = "reports",
    run_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    approval_min_score: float | None = None,
) -> dict[str, Path]:
    """Save opportunities as JSON, Markdown, and an approval template.

    Only opportunities scoring >= ``approval_min_score`` (default from
    REVIEW_MIN_SCORE, or 8.0) reach the approval/review queue. The full JSON and
    Markdown reports still list everything that was found.
    """

    run_id = run_id or datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M-utc")
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    if approval_min_score is None:
        approval_min_score = _review_min_score()
    approved_queue = [item for item in opportunities if item.opportunity_score >= approval_min_score]

    metadata = dict(metadata or {})
    metadata["review_min_score"] = approval_min_score
    metadata["reached_review_threshold"] = len(approved_queue)

    data = {
        "run_id": run_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "metadata": metadata,
        "opportunities": [asdict(item) for item in opportunities],
        "final_ranking": [
            {
                "rank": idx + 1,
                "event_title": item.event_title,
                "opportunity_score": item.opportunity_score,
                "posting_recommendation": item.posting_recommendation,
            }
            for idx, item in enumerate(sorted(opportunities, key=lambda x: x.opportunity_score, reverse=True))
        ],
    }

    json_path = output_path / f"{run_id}-soccer-content-opportunities.json"
    markdown_path = output_path / f"{run_id}-soccer-content-opportunities.md"
    approval_path = output_path / f"{run_id}-buffer-approval-template.json"

    json_path.write_text(json.dumps(data, indent=2, ensure_ascii=True), encoding="utf-8")
    markdown_path.write_text(render_markdown(opportunities, data), encoding="utf-8")
    approval_path.write_text(
        json.dumps(_approval_template(approved_queue, run_id, approval_min_score), indent=2),
        encoding="utf-8",
    )

    return {
        "json": json_path,
        "markdown": markdown_path,
        "approval_template": approval_path,
    }


def _review_min_score() -> float:
    try:
        return float(os.getenv("REVIEW_MIN_SCORE", "8.0"))
    except (TypeError, ValueError):
        return 8.0


def render_markdown(opportunities: list[ContentOpportunity], data: dict[str, Any]) -> str:
    """Render a readable report for human review."""

    lines = [
        "# World Soccer View Viral Content Opportunities",
        "",
        f"Run ID: {data.get('run_id', '')}",
        f"Generated at: {data.get('generated_at', '')}",
        "",
    ]

    for idx, item in enumerate(opportunities, 1):
        lines.extend(
            [
                f"## {idx}. {item.event_title}",
                "",
                f"**Opportunity Score:** {item.opportunity_score}/10",
                f"**Best Content Angle:** {item.best_content_angle}",
                f"**Posting Recommendation:** {item.posting_recommendation}",
                "",
                "**Source Links:**",
                *[f"- {link}" for link in item.source_links],
                "",
                f"**What Happened:** {item.what_happened}",
                "",
                f"**Why People Care:** {item.why_people_care}",
                "",
                f"**Viral Potential:** {item.viral_potential}",
                "",
                f"**Copyright Risk:** {item.copyright_risk}. {item.copyright_risk_notes}",
                "",
                "**3 Hooks:**",
                *[f"{hook_idx}. {hook}" for hook_idx, hook in enumerate(item.hooks, 1)],
                "",
                "**30 Second Voiceover Script:**",
                "",
                item.voiceover_script,
                "",
                f"**YouTube Shorts Title:** {item.title}",
                f"**Caption:** {item.caption}",
                f"**Hashtags:** {' '.join(item.hashtags)}",
                "",
                "---",
                "",
            ]
        )

    ranked = sorted(opportunities, key=lambda x: x.opportunity_score, reverse=True)
    if ranked:
        fastest = min(ranked, key=_production_complexity)
        lowest_risk = min(ranked, key=lambda x: {"Low": 0, "Medium": 1, "High": 2}.get(x.copyright_risk, 1))
        lines.extend(
            [
                "## Final Ranking",
                "",
                *[
                    f"{idx}. {item.event_title} - {item.opportunity_score}/10"
                    for idx, item in enumerate(ranked, 1)
                ],
                "",
                "## Best Opportunity of the Day",
                "",
                f"**{ranked[0].event_title}.** {ranked[0].why_people_care}",
                "",
                "## Fastest Opportunity",
                "",
                f"**{fastest.event_title}.** It can be produced quickly with source headlines, stills, graphics, and voiceover.",
                "",
                "## Lowest Copyright Risk Opportunity",
                "",
                f"**{lowest_risk.event_title}.** {lowest_risk.copyright_risk_notes}",
                "",
            ]
        )

    return "\n".join(lines)


def _approval_template(
    opportunities: list[ContentOpportunity],
    run_id: str,
    review_min_score: float = 0.0,
) -> dict[str, Any]:
    posts = []
    for idx, item in enumerate(opportunities, 1):
        hook = item.hooks[0] if item.hooks else item.title
        posts.append(
            {
                "id": f"{run_id}-{idx:02d}",
                "approved": False,
                "event_title": item.event_title,
                "profile_ids": [],
                "review_metadata": {
                    "opportunity_score": item.opportunity_score,
                    "copyright_risk": str(item.copyright_risk or "medium").lower(),
                    "source_links": list(item.source_links),
                    "posting_recommendation": item.posting_recommendation,
                    "what_happened": item.what_happened,
                    "why_people_care": item.why_people_care,
                },
                "public_content": {
                    "hook": hook,
                    "title": item.title,
                    "script": item.voiceover_script,
                    "caption": item.caption,
                    "hashtags": list(item.hashtags),
                    "video_url": "",
                    "video_path": "",
                    "thumbnail_url": "",
                    "scheduled_at": "",
                },
            }
        )
    return {
        "instructions": (
            "Review with: python main.py review. Generate videos with: python main.py generate. "
            "Set approved to true and provide a public video_url (Buffer needs a reachable URL), "
            "then dry-run: python main.py publish --dry-run. Channel ids come from profile_ids or "
            "BUFFER_PROFILE_IDS in .env."
        ),
        "review_min_score": review_min_score,
        "posts": posts,
    }


def _clean_list(value: Any, limit: int = 10) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()][:limit]


def _clean_links(value: Any) -> list[str]:
    return [item for item in _clean_list(value, limit=10) if item.startswith(("http://", "https://"))]


def _clean_hashtags(value: Any) -> list[str]:
    tags = []
    for item in _clean_list(value, limit=20):
        tag = item.strip()
        if not tag:
            continue
        if not tag.startswith("#"):
            tag = f"#{tag}"
        tag = re.sub(r"[^#A-Za-z0-9_]", "", tag)
        if len(tag) > 1 and tag not in tags:
            tags.append(tag)
    defaults = ["#WorldCup", "#Soccer", "#Football", "#SoccerNews"]
    for tag in defaults:
        if len(tags) >= 10:
            break
        if tag not in tags:
            tags.append(tag)
    return tags[:10]


def _bounded_float(value: Any, low: float, high: float, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _title_case_choice(value: Any, choices: set[str], default: str) -> str:
    text = str(value or "").strip()
    if text in choices:
        return text
    normalized = text.lower()
    for choice in choices:
        if choice.lower() == normalized:
            return choice
    return default


_GENERIC_HOOKS = {
    "this soccer story is moving fast",
    "here is why fans are talking",
    "do not miss this football moment",
    "don't miss this football moment",
}

_BANNED_CAPTION_SUFFIXES = (
    "what is your take?",
    "what's your take?",
    "what do you think?",
    "let me know in the comments",
)

_BOILERPLATE_SCRIPT_PHRASES = (
    "is one of the soccer stories to watch today",
    "the reason it matters is simple: it gives fans a clear debate",
    "that is how this becomes original content, not just a repost",
    "use the headline, a player photo, a simple timeline, and your own take",
    "world cup nights like this do not need full match footage",
    "the story, the stakes, and the reaction are enough",
    "another line in an incredible career",
    "another reason this world cup is unmissable",
    "when mbappé steps up, the moment usually follows",
    "when mbappe steps up, the moment usually follows",
    "on the biggest stage, the team nobody expected to compete just made everyone pay attention",
    "that is world cup football",
    "it is the kind of soccer headline that spreads fast because fans instantly have an opinion",
    "is the name on everyone's lips",
    "is the name on everyones lips",
    "on the world cup stage, moments like this separate legends from the rest of the field",
    "every pass, every run, and every roar from the crowd adds to a story the whole planet is watching",
    "this headline is still trending everywhere",
    "fans still breaking down every detail",
)

_BANNED_SCRIPT_RES = (
    re.compile(r"[^.]+\bis the name on everyone'?s lips\b[^.]*\.?\s*", re.IGNORECASE),
    re.compile(r"on the world cup stage[^.]*\.?\s*", re.IGNORECASE),
    re.compile(r"every pass,\s*every run[^.]*\.?\s*", re.IGNORECASE),
)

_PLAYER_DISPLAY: dict[str, str] = {
    "mbappe": "Mbappé",
    "mbappé": "Mbappé",
    "messi": "Messi",
    "ronaldo": "Ronaldo",
    "haaland": "Haaland",
    "yamal": "Yamal",
    "bellingham": "Bellingham",
    "neymar": "Neymar",
    "vinicius": "Vinicius",
    "saka": "Saka",
    "palmer": "Palmer",
    "musiala": "Musiala",
    "wirtz": "Wirtz",
    "dembele": "Dembele",
    "dembélé": "Dembele",
    "kane": "Kane",
    "de bruyne": "De Bruyne",
    "salah": "Salah",
    "lewandowski": "Lewandowski",
    "modric": "Modric",
    "modrić": "Modric",
    "vozinha": "Vozinha",
}

_SORTED_PLAYER_KEYS = sorted(_PLAYER_DISPLAY.keys(), key=len, reverse=True)


def _story_text(story: StorySource) -> str:
    return f"{story.title} {story.summary}".strip()


def _story_lower(story: StorySource) -> str:
    return _story_text(story).lower()


def _find_player(text: str, *, title: str = "") -> str | None:
    """Return the story's main player — title match wins over body mentions."""

    title_l = (title or text).lower()
    body_l = text.lower()
    for key in _SORTED_PLAYER_KEYS:
        if key in title_l:
            return _PLAYER_DISPLAY[key]
    for key in _SORTED_PLAYER_KEYS:
        if key in body_l:
            return _PLAYER_DISPLAY[key]
    return None


def _strip_boilerplate(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.lower() in {"null", "none", "n/a"}:
        return ""
    for pattern in _BANNED_SCRIPT_RES:
        cleaned = pattern.sub("", cleaned)
    for phrase in _BOILERPLATE_SCRIPT_PHRASES:
        cleaned = re.sub(re.escape(phrase), "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\bto hit\s*[—–-]?\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*[—–-]\s*and\s*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*[—–-]\s*$", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" .,-—–")
    return cleaned


def _has_boilerplate_remnants(text: str) -> bool:
    lower = (text or "").lower()
    if any(phrase in lower for phrase in _BOILERPLATE_SCRIPT_PHRASES):
        return True
    return bool(re.search(r"\bto hit\b|—\s*and\b|\.\.\.\s*$", text, flags=re.IGNORECASE))


def _hook_phrase(text: str, max_words: int = 7) -> str:
    cleaned = re.sub(r"[^\w\s'-]", " ", text)
    words = [w for w in cleaned.split() if w.lower() not in {"the", "a", "an", "in", "at", "to", "for", "of", "and"}]
    phrase = " ".join(words[:max_words]).strip()
    return phrase.upper() if phrase else "THIS CHANGES EVERYTHING"


def _sanitize_hooks(hooks: list[str], event_title: str) -> list[str]:
    cleaned: list[str] = []
    for hook in hooks:
        text = str(hook).strip()
        if not text or text.lower() in _GENERIC_HOOKS:
            continue
        cleaned.append(text)
    if len(cleaned) >= 3:
        return cleaned[:3]
    story = StorySource(title=event_title, url="", summary="")
    angle = _infer_angle(event_title.lower())
    generated = _fallback_hooks(story, angle)
    for hook in generated:
        if hook not in cleaned:
            cleaned.append(hook)
        if len(cleaned) >= 3:
            break
    return cleaned[:3]


def _sanitize_caption(caption: str, event_title: str) -> str:
    text = caption.strip()
    for suffix in _BANNED_CAPTION_SUFFIXES:
        if text.lower().endswith(suffix):
            text = text[: -len(suffix)].strip(" .-")
    if not text or text.lower() == event_title.lower() or "what is your take" in text.lower():
        story = StorySource(title=event_title, url="", summary="")
        return _fallback_caption(story, _infer_angle(event_title.lower()), _short_title(event_title), "")
    return text


def _sanitize_script(script: str, event_title: str = "") -> str:
    cleaned = _strip_boilerplate(script)
    if cleaned and len(cleaned.split()) >= 8 and not _has_boilerplate_remnants(cleaned):
        return cleaned
    if event_title:
        story = StorySource(title=event_title, url="", summary=cleaned or script)
        angle = _infer_angle(_story_lower(story) or event_title.lower())
        return _strip_boilerplate(
            _fallback_voiceover(story, angle, _short_title(event_title), cleaned or script or event_title)
        )
    return cleaned or script


def _fallback_why_people_care(story: StorySource, angle: str) -> str:
    text = _story_lower(story)
    player = _find_player(story.title + " " + story.summary, title=story.title)
    if angle == "Underdog Story":
        return "A smaller nation or unfancied team grabbing a result on the biggest stage always stops the scroll."
    if angle == "Controversy":
        return "Fans are arguing about the call, the fallout, and what it means for the rest of the tournament."
    if angle == "Player Spotlight" and player:
        return f"{player} doing something historic or decisive is exactly the kind of moment short-form soccer thrives on."
    if "world cup" in text:
        return "World Cup nights like this create instant debate, emotion, and clips people replay all night."
    if "transfer" in text or "deal" in text:
        return "Transfer windows move fast — fans want the story behind the headline, not just the rumor."
    return "It is a clear, emotional soccer moment that fans can react to without needing full match footage."


def _pick_hook(hooks: list[str], seed_key: str, fallback: str = "") -> str:
    from story_media import story_seed

    cleaned = [h.strip() for h in hooks if h and str(h).strip()]
    if not cleaned:
        return fallback
    return cleaned[story_seed(seed_key) % len(cleaned)]


def _fallback_hooks(story: StorySource, angle: str) -> list[str]:
    text = _story_lower(story).replace("hat-trick", "hat trick")
    title = story.title
    player = _find_player(story.title + " " + story.summary, title=story.title)
    hooks: list[str] = []

    if player and any(w in text for w in ["record", "history", "historic", "first", "top scorer", "hat trick", "goals", "masterclass"]):
        if "record" in text or "history" in text or "top scorer" in text:
            hooks.extend([
                f"{player.upper()} JUST MADE HISTORY",
                f"HISTORY FOR {player.upper()}",
                f"{player.split()[-1].upper()} REWROTE THE RECORD BOOKS",
            ])
        elif "masterclass" in text:
            hooks.extend([
                f"{player.upper()} MASTERCLASS",
                f"THAT WAS ALL {player.split()[-1].upper()}",
                f"{player.upper()} TOOK OVER",
            ])
        elif "hat trick" in text:
            hooks.extend([
                f"{player.upper()} HAT TRICK ENERGY",
                f"THREE FOR {player.split()[-1].upper()}",
                f"{player.upper()} COULD NOT STOP",
            ])
        else:
            hooks.extend([
                f"{player.upper()} DID IT AGAIN",
                f"{player.split()[-1].upper()} STRIKES",
                f"ALL EYES ON {player.split()[-1].upper()}",
            ])
    elif any(w in text for w in ["var", "referee", "offside", "penalty", "controversy"]):
        hooks.extend(["THIS VAR CALL IS INSANE", "THE REFS GOT THIS WRONG", _hook_phrase(title)])
    elif any(w in text for w in ["shock", "stunned", "upset", "underdog", "draw", "held", "stun"]):
        hooks.extend(["NOBODY SAW THIS COMING", "THE WORLD CUP JUST GOT WILD", _hook_phrase(title)])
    elif any(w in text for w in ["transfer", "deal", "signing", "medical", "here we go"]):
        hooks.extend(["DEAL ALERT", "THIS MOVE CHANGES EVERYTHING", _hook_phrase(title)])
    elif player:
        last = player.split()[-1].upper()
        hooks.extend([
            f"{player.upper()} WORLD CUP MOMENT",
            f"{last} SHOWED UP",
            f"THIS {last} CLIP",
            _hook_phrase(title),
        ])
    elif "world cup" in text:
        hooks.extend(["WORLD CUP DRAMA", _hook_phrase(title), "THIS IS WHY WE WATCH"])
    else:
        hooks.extend([_hook_phrase(title), "FOOTBALL JUST GOT CRAZY", "YOU NEED TO SEE THIS"])

    # Angle-specific alternates so all 3 differ
    if angle == "Underdog Story" and not player and "NOBODY SAW THIS COMING" not in hooks:
        hooks.insert(0, "THE UNDERDOG STRUCK")
    if angle == "Player Spotlight" and player:
        spotlight_hook = f"{player.upper()} WORLD CUP MOMENT"
        if spotlight_hook not in hooks and not hooks:
            hooks.insert(0, spotlight_hook)

    unique: list[str] = []
    for hook in hooks:
        hook = hook.strip()
        if hook and hook not in unique:
            unique.append(hook)
    alternates = [
        _hook_phrase(title, max_words=5),
        "THIS IS WORLD CUP FOOTBALL",
        "THE INTERNET IS SPLIT",
        "WHAT A STORY",
    ]
    for alt in alternates:
        if len(unique) >= 3:
            break
        if alt not in unique:
            unique.append(alt)
    return unique[:3]


def _fallback_caption(story: StorySource, angle: str, title: str, what: str) -> str:
    text = _story_lower(story)
    player = _find_player(story.title + " " + story.summary, title=story.title)
    lead = _short_title(title, max_chars=72)
    fact = _strip_boilerplate(what) or lead
    first_sentence = re.split(r"(?<=[.!?])\s+", fact)[0].strip()
    if first_sentence and len(first_sentence) >= 30:
        return first_sentence if len(first_sentence) <= 120 else first_sentence[:117].rsplit(" ", 1)[0] + "..."

    if player:
        player_lower = player.lower()
        if player_lower in lead.lower() and len(lead) > 40:
            return lead
        return f"{player} — {lead}"
    if angle == "Underdog Story":
        return f"{lead}. The underdog story the World Cup needed."
    if "world cup" in text:
        return f"{lead}. This is why the World Cup hits different."
    return lead


def _fallback_voiceover(story: StorySource, angle: str, title: str, what: str) -> str:
    text = _story_lower(story)
    player = _find_player(story.title + " " + story.summary, title=story.title)
    fact = _strip_boilerplate(what) or title
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", fact) if s.strip()]
    sentences = [s for s in sentences if not any(p in s.lower() for p in _BOILERPLATE_SCRIPT_PHRASES)]
    if sentences:
        body = " ".join(sentences[:3])
        if len(body.split()) >= 12:
            return body

    if angle == "Underdog Story":
        return f"Nobody had this scripted. {fact}".strip()
    if angle == "Controversy":
        return f"This one is already dividing fans. {title}. The fallout will follow this team all tournament."
    if player:
        from story_media import story_seed

        openers = [
            f"{player} is back in the headlines.",
            f"All eyes on {player} again.",
            f"This is a big moment for {player}.",
        ]
        lead = openers[story_seed(title, player) % len(openers)]
        return f"{lead} {fact}".strip()
    if "world cup" in text:
        return f"{title}. {fact}".strip()
    return f"{title}. {fact}".strip()


def _infer_angle(text: str) -> str:
    normalized = text.replace("hat-trick", "hat trick")
    if any(key in normalized for key in _SORTED_PLAYER_KEYS) and any(
        word in normalized for word in ["goal", "scored", "record", "hat trick", "debut", "nets", "brace", "masterclass"]
    ):
        return "Player Spotlight"
    if any(word in normalized for word in ["underdog", "shock", "stun"]):
        return "Underdog Story"
    if any(word in text for word in ["controversy", "backlash", "fifa", "var", "gesture", "fight"]):
        return "Controversy"
    if any(word in text for word in ["transfer", "clause", "sign", "deal", "bid"]):
        return "Breaking News"
    if any(word in text for word in ["save", "tactical", "mistake", "goalkeeper", "pressing"]):
        return "Tactical Breakdown"
    if re.search(r"\b(superstar|star player|injury|captain)\b", normalized):
        return "Player Spotlight"
    return "Storytelling"


def _hashtags_for_story(text: str) -> list[str]:
    tags = ["#Soccer", "#Football", "#SoccerNews", "#WorldSoccerView"]
    keyword_tags = [
        ("world cup", "#WorldCup"),
        ("premier league", "#PremierLeague"),
        ("champions league", "#ChampionsLeague"),
        ("la liga", "#LaLiga"),
        ("bundesliga", "#Bundesliga"),
        ("serie a", "#SerieA"),
        ("mls", "#MLS"),
        ("transfer", "#TransferNews"),
        ("var", "#VAR"),
        ("neymar", "#Neymar"),
        ("messi", "#Messi"),
        ("ronaldo", "#Ronaldo"),
    ]
    for keyword, tag in keyword_tags:
        if keyword in text and tag not in tags:
            tags.append(tag)
    while len(tags) < 10:
        tags.append(["#FootballStories", "#SoccerTikTok", "#FIFA", "#SportsContent", "#Shorts"][len(tags) % 5])
    return tags[:10]


def _short_title(title: str, max_chars: int = 82) -> str:
    cleaned = re.sub(r"\s+", " ", title).strip(" -|")
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 3].rstrip() + "..."


def _production_complexity(item: ContentOpportunity) -> int:
    risk_score = {"Low": 0, "Medium": 2, "High": 4}.get(item.copyright_risk, 2)
    controversy_score = 2 if item.best_content_angle == "Controversy" else 0
    return risk_score + controversy_score


def repair_post_public_content(post: dict[str, Any], *, summary: str = "") -> bool:
    """Rebuild hook/script/caption for one approval post from its headline + source summary."""

    import approval as ap

    event_title = str(post.get("event_title") or ap.public_field(post, "title", "")).strip()
    if not event_title:
        return False

    old_script = str(ap.public_field(post, "script", ""))
    fact = _strip_boilerplate(old_script)
    source_summary = _strip_boilerplate(summary)
    if source_summary and (
        not fact
        or len(fact.split()) < 8
        or _has_boilerplate_remnants(old_script)
        or "..." in old_script
        or old_script.lower().count(event_title[:24].lower()) > 1
    ):
        fact = source_summary
    if not fact or len(fact.split()) < 8:
        fact = source_summary or event_title
    if fact.lower() in {"null", "none"} or len(fact.split()) < 6:
        fact = event_title

    story = StorySource(title=event_title, url="", summary=fact)
    angle = _infer_angle(_story_lower(story) or event_title.lower())
    title = _short_title(event_title)
    hooks = _fallback_hooks(story, angle)
    post_id = str(post.get("id") or event_title)
    hook = _pick_hook(hooks, post_id, _hook_phrase(event_title))
    script = _sanitize_script(_fallback_voiceover(story, angle, title, fact), event_title)
    script = _strip_boilerplate(script)
    caption = _fallback_caption(story, angle, title, fact)

    ap.set_public_field(post, "hook", hook)
    ap.set_public_field(post, "title", event_title)
    ap.set_public_field(post, "script", script)
    ap.set_public_field(post, "caption", caption)
    ap.set_public_field(post, "captions", [])
    return True


def repair_approval_file(approval_path: Path, *, raw_dir: Path | None = None) -> int:
    """Repair all posts in an approval JSON using matching raw source summaries."""

    import approval as ap

    payload = json.loads(approval_path.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if not isinstance(posts, list):
        return 0

    run_id = approval_path.name.split("-buffer-approval")[0]
    raw_path = (raw_dir or Path("data/raw")) / f"{run_id}-ranked-source-stories.json"
    sources_by_url: dict[str, str] = {}
    sources_by_title: dict[str, str] = {}
    if raw_path.exists():
        for item in json.loads(raw_path.read_text(encoding="utf-8")):
            if not isinstance(item, dict):
                continue
            src_title = str(item.get("title", "")).strip()
            src_summary = _strip_boilerplate(str(item.get("summary", "")))
            url = str(item.get("url", "")).strip()
            if src_title:
                sources_by_title[src_title.lower()] = src_summary
            if url:
                sources_by_url[url] = src_summary

    repaired = 0
    for post in posts:
        event_title = str(post.get("event_title") or ap.public_field(post, "title", "")).strip()
        links = ap.review_field(post, "source_links", []) or []
        summary = sources_by_title.get(event_title.lower(), "")
        if not summary:
            for link in links:
                summary = sources_by_url.get(str(link).strip(), "")
                if summary:
                    break
        if not summary and raw_path.exists():
            title_tokens = {t for t in re.findall(r"[a-z]{4,}", event_title.lower()) if t not in {"world", "live", "updates", "held"}}
            best_score = 0
            for item in json.loads(raw_path.read_text(encoding="utf-8")):
                if not isinstance(item, dict):
                    continue
                candidate = _strip_boilerplate(str(item.get("summary", "")))
                if not candidate or len(candidate.split()) < 8:
                    continue
                other_title = str(item.get("title", "")).lower()
                overlap = len(title_tokens & {t for t in re.findall(r"[a-z]{4,}", other_title + " " + candidate.lower())})
                if overlap > best_score:
                    best_score = overlap
                    summary = candidate
        if repair_post_public_content(post, summary=summary):
            repaired += 1

    approval_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
    return repaired
