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
from typing import Any
from urllib.parse import urlparse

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

VIRAL_KEYWORDS = {
    "world cup": 2.4,
    "fifa": 1.8,
    "emotional": 1.8,
    "tears": 1.8,
    "cried": 1.8,
    "underdog": 1.8,
    "shock": 1.7,
    "stun": 1.6,
    "historic": 1.5,
    "fight": 1.5,
    "brawl": 1.5,
    "red card": 1.4,
    "mistake": 1.4,
    "own goal": 1.4,
    "goalkeeper": 1.2,
    "celebration": 1.4,
    "controversy": 1.5,
    "var": 1.3,
    "transfer": 1.2,
    "clause": 1.2,
    "ban": 1.1,
    "injury": 1.1,
    "neymar": 1.0,
    "messi": 1.0,
    "ronaldo": 1.0,
    "premier league": 0.9,
    "real madrid": 0.9,
    "barcelona": 0.9,
    "manchester united": 0.9,
    "liverpool": 0.8,
    "arsenal": 0.8,
    "chelsea": 0.8,
    "mls": 0.7,
}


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

    publish = subparsers.add_parser("publish", help="Post approved videos through Buffer")
    publish.add_argument("--approval-file", required=True, help="Path to a generated buffer approval JSON file")
    publish.add_argument("--dry-run", action="store_true", help="Show what would be posted without calling Buffer")

    subparsers.add_parser("profiles", help="List connected Buffer channels (formerly profiles)")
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

    print("Generated content opportunities:")
    for idx, item in enumerate(opportunities, 1):
        print(f"{idx}. {item.event_title} ({item.opportunity_score}/10) - {item.posting_recommendation}")

    print("\nSaved files:")
    for label, path in outputs.items():
        print(f"- {label}: {path}")

    report_path = outputs.get("markdown")
    if report_path is not None:
        print(f"\nReport: {report_path}")
    return 0


def run_publish(args: argparse.Namespace) -> int:
    from buffer import publish_approved_posts

    results = publish_approved_posts(args.approval_file, dry_run=args.dry_run)
    if not results:
        print("No approved posts found in approval file.")
        return 0

    for result in results:
        if result.status == "failed":
            print(f"FAILED {result.post_id} {result.event_title}: {result.error}")
        else:
            print(f"{result.status.upper()} {result.post_id} {result.event_title}")
            if args.dry_run and result.response:
                print(json.dumps(result.response, indent=2))

    return 1 if any(result.status == "failed" for result in results) else 0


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
    seen: set[str] = set()
    ranked: list[StorySource] = []
    for story in stories:
        if not story.title or not story.url:
            continue
        key = _story_key(story)
        if key in seen:
            continue
        seen.add(key)
        story.score_hint = score_story(story)
        ranked.append(story)
    ranked.sort(key=lambda story: story.score_hint, reverse=True)
    return ranked


def score_story(story: StorySource) -> float:
    text = f"{story.title} {story.summary} {' '.join(story.tags)}".lower()
    score = 3.0
    for keyword, weight in VIRAL_KEYWORDS.items():
        if keyword in text:
            score += weight
    if any(tag.lower() == "world cup" for tag in story.tags):
        score += 1.5
    if any(word in text for word in ["last 24", "today", "breaking", "live"]):
        score += 0.6
    if any(word in text for word in ["analysis", "explained", "why"]):
        score += 0.4
    return round(min(score, 10.0), 1)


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
