"""World Soccer View story scoring.

During the World Cup, this prioritizes tournament content first, then shock
upsets/underdogs, then niche global stories, then big-name players, and finally
transfers/MLS/club news. Keep the account global, tournament-focused, and
story-driven rather than a transfer repost feed.

The raw weighted sum is intentionally large; it is normalized to a 1-10
"opportunity" scale (monotonic with the raw score) so the rest of the pipeline
(ranking, auto-approval threshold, reports) keeps working unchanged.
"""

from __future__ import annotations

import re
from typing import Any

# Tiered keyword weights. Higher = more important. World Cup dominates by design.
KEYWORD_WEIGHTS: dict[str, int] = {
    # Tier 1 - World Cup: highest priority
    "world cup": 100,
    "fifa world cup": 100,
    "2026 world cup": 110,
    "group stage": 80,
    "knockout stage": 90,
    "round of 32": 85,
    "round of 16": 90,
    "last 16": 90,
    "quarterfinal": 95,
    "semifinal": 100,
    "final": 120,
    "eliminated": 85,
    "elimination": 85,
    "advances": 85,
    "qualification": 70,
    "qualifies": 75,
    "group standings": 75,
    "must win": 80,
    "host nation": 80,
    "fifa": 60,
    # Tier 2 - Shock, upset, underdog
    "shock": 90,
    "shocking": 90,
    "upset": 90,
    "stunned": 90,
    "stuns": 90,
    "underdog": 85,
    "historic": 80,
    "history": 70,
    "miracle": 85,
    "giant killer": 90,
    "giant-killer": 90,
    "comeback": 75,
    "late winner": 80,
    "last minute": 75,
    "injury time": 75,
    "penalty shootout": 80,
    "red card": 65,
    "controversy": 70,
    "var": 65,
    # Tier 3 - Niche/global soccer
    "small nation": 70,
    "first ever": 80,
    "first world cup": 80,
    "debut": 65,
    "debutant": 70,
    "cinderella": 80,
    "dark horse": 75,
    "africa": 55,
    "asia": 55,
    "concacaf": 55,
    "conmebol": 55,
    "caf": 55,
    "afc": 55,
    "smaller nation": 70,
    "ranked": 45,
    "lowest ranked": 70,
    "undefeated": 60,
    # Tier 4 - Big names
    "messi": 75,
    "lionel messi": 80,
    "ronaldo": 75,
    "cristiano ronaldo": 80,
    "mbappe": 75,
    "kylian mbappe": 80,
    "yamal": 75,
    "lamine yamal": 80,
    "bellingham": 70,
    "jude bellingham": 75,
    "haaland": 70,
    "vinicius": 70,
    "vinicius jr": 75,
    "musiala": 65,
    "wirtz": 65,
    "palmer": 65,
    "saka": 65,
    "dembele": 65,
    "neymar": 65,
    # Tier 5 - Transfers and club stories
    "here we go": 50,
    "fabrizio": 50,
    "fabrizio romano": 55,
    "transfer": 40,
    "transfer news": 45,
    "signing": 40,
    "medical": 40,
    "contract": 35,
    "loan": 35,
    "bid": 35,
    "deal agreed": 45,
    # Tier 6 - MLS and US soccer
    "mls": 45,
    "inter miami": 50,
    "usmnt": 60,
    "us soccer": 50,
    "usa": 55,
    "mexico": 55,
    "canada": 55,
}

# National teams / countries to track. Boosted on their own and boosted more when
# World Cup is also mentioned (a tracked team in a World Cup context is gold).
WORLD_CUP_TEAMS_TO_TRACK: list[str] = [
    # Hosts (2026)
    "united states", "usa", "mexico", "canada",
    # CONMEBOL
    "argentina", "brazil", "uruguay", "colombia", "ecuador", "peru", "chile",
    "paraguay", "bolivia", "venezuela",
    # UEFA
    "france", "england", "spain", "germany", "portugal", "netherlands", "italy",
    "belgium", "croatia", "switzerland", "denmark", "poland", "serbia", "austria",
    "scotland", "wales", "ukraine", "turkey", "norway", "sweden",
    # CAF
    "morocco", "senegal", "nigeria", "ghana", "cameroon", "ivory coast",
    "cote d'ivoire", "egypt", "algeria", "tunisia", "south africa", "mali",
    "cape verde",
    # AFC
    "japan", "south korea", "korea", "iran", "iraq", "saudi arabia", "australia",
    "qatar", "uzbekistan", "jordan",
    # CONCACAF (besides hosts)
    "costa rica", "panama", "jamaica", "honduras",
    # OFC
    "new zealand",
]

# A tracked team mention is worth this much; extra when in a World Cup context.
TEAM_WEIGHT = 30
TEAM_WORLD_CUP_BONUS = 40

# Smaller contextual nudges.
RECENCY_TERMS = ("last 24", "today", "breaking", "live", "tonight")
RECENCY_WEIGHT = 15
ANALYSIS_TERMS = ("analysis", "explained", "preview", "tactical")
ANALYSIS_WEIGHT = 10

WORLD_CUP_TERMS = ("world cup", "fifa world cup", "2026 world cup")

# Soccer only. Exclude every other sport entirely. Matched on word boundaries,
# and chosen to avoid soccer-ambiguous words: we deliberately do NOT exclude
# "football" (global = soccer), "knockout" (knockout stage), "final", "league",
# "boxing" (Boxing Day fixtures), "outfield", "try", "ace", or "rebound".
EXCLUDED_SPORT_TERMS: tuple[str, ...] = (
    # Cricket
    "cricket", "t20", "t20i", "odi", "icc", "wicket", "wickets", "wicketkeeper",
    "innings", "lbw", "batsman", "batsmen", "batter", "bowler", "bowled",
    "bowling", "all-rounder", "the ashes", "ipl", "run chase", "run-chase",
    "test match", "stumps", "crease", "no-ball", "maiden over",
    "county championship",
    # American football
    "nfl", "super bowl", "touchdown", "quarterback", "gridiron",
    # Basketball
    "nba", "wnba", "basketball", "slam dunk",
    # Baseball
    "mlb", "baseball", "home run", "world series",
    # Ice hockey
    "nhl", "ice hockey", "puck", "stanley cup",
    # Tennis
    "tennis", "wimbledon", "atp tour", "wta", "roland garros",
    # Golf
    "golf", "pga tour", "ryder cup",
    # Rugby
    "rugby", "scrum", "six nations", "lineout",
    # Motorsport
    "formula 1", "f1", "grand prix", "nascar", "motogp",
    # Combat sports
    "ufc", "mma", "boxing match", "title fight",
    # Other
    "darts", "snooker", "afl", "grand slam",
)

_EXCLUDED_PATTERNS = [
    re.compile(r"\b" + re.escape(term) + r"\b", re.IGNORECASE)
    for term in EXCLUDED_SPORT_TERMS
]


def is_excluded_sport(title: str, summary: str = "", tags: list[str] | None = None) -> bool:
    """Return True if the story is a non-soccer sport (e.g. cricket) to drop."""

    text = f"{title} {summary} {' '.join(tags or [])}".strip().lower()
    if not text:
        return False
    return any(pattern.search(text) for pattern in _EXCLUDED_PATTERNS)

# Normalization constant: smaller -> World Cup stories climb toward 10 faster.
_NORMALIZE_K = 25.0
_BASELINE_SCORE = 3.0

_KEYWORD_PATTERNS = [
    (re.compile(r"\b" + re.escape(keyword) + r"\b", re.IGNORECASE), weight)
    for keyword, weight in KEYWORD_WEIGHTS.items()
]
_TEAM_PATTERNS = [
    (team, re.compile(r"\b" + re.escape(team) + r"\b", re.IGNORECASE))
    for team in WORLD_CUP_TEAMS_TO_TRACK
]


def raw_score(title: str, summary: str = "", tags: list[str] | None = None) -> float:
    """Compute the uncapped weighted score for a story's text."""

    text = f"{title} {summary} {' '.join(tags or [])}".strip().lower()
    if not text:
        return 0.0

    score = 0.0
    for pattern, weight in _KEYWORD_PATTERNS:
        if pattern.search(text):
            score += weight

    world_cup_context = any(term in text for term in WORLD_CUP_TERMS)
    for _team, pattern in _TEAM_PATTERNS:
        if pattern.search(text):
            score += TEAM_WEIGHT
            if world_cup_context:
                score += TEAM_WORLD_CUP_BONUS

    if any(term in text for term in RECENCY_TERMS):
        score += RECENCY_WEIGHT
    if any(term in text for term in ANALYSIS_TERMS):
        score += ANALYSIS_WEIGHT

    return score


def normalize(raw: float) -> float:
    """Map an uncapped raw score to a monotonic 1-10 opportunity score."""

    if raw <= 0:
        return _BASELINE_SCORE
    value = 1.0 + 9.0 * (raw / (raw + _NORMALIZE_K))
    return round(min(value, 10.0), 1)


def score_text(title: str, summary: str = "", tags: list[str] | None = None) -> float:
    """Normalized 1-10 opportunity score from raw text fields."""

    return normalize(raw_score(title, summary, tags))


def score_story(story: Any) -> float:
    """Score a story-like object exposing title/summary/tags attributes."""

    title = str(getattr(story, "title", "") or "")
    summary = str(getattr(story, "summary", "") or "")
    tags = list(getattr(story, "tags", []) or [])
    return score_text(title, summary, tags)
