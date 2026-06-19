# World Soccer View Automation

A mostly hands-off, copyright-safe short-form soccer content system. It scouts
viral soccer stories, writes scripts, prepares vertical videos, builds approval
files, and publishes approved posts through Buffer. Every step can also be run
manually, and anything that could publish defaults to dry-run.

## Pipeline At A Glance

```
scout  ->  review  ->  generate  ->  upload  ->  publish (dry-run)  ->  publish (--execute)
```

- **scout** - find + score viral soccer stories, write scripts, build the approval queue.
- **review** - manually approve/reject/edit each post.
- **generate** - build clean 9:16 text videos for approved posts (no copyrighted footage).
- **upload** - upload generated videos to GitHub Releases and write public `video_url`s back.
- **publish** - read the approval file and post approved items to Buffer. Dry-run by default.

`run_daily.py` runs the whole thing. In manual mode it stops at the approval
queue; in auto mode it auto-approves only high-scoring, low-copyright-risk
stories, generates videos, and publishes.

## Files

- `main.py` - CLI: `scout`, `review`, `dashboard`, `worker`, `generate`, `upload`, `publish`, `profiles`, `music`, `assets`.
- `worker.py` - continuous loop: scout + live-publish site-approved posts.
- `run_daily.py` - full daily pipeline (manual or auto).
- `youtube.py` - content model, AI/fallback generation, report + approval output.
- `review_queue.py` - interactive (terminal) approval review.
- `review_server.py` - local web dashboard for preview + one-click approve.
- `music.py` - automatic football-edit music selection by story type.
- `video_generator.py` - safe vertical video creation (Pillow + FFmpeg, or MoviePy).
- `uploader.py` - upload videos to GitHub Releases for public `video_url`s.
- `buffer.py` - Buffer GraphQL API client and publisher.
- `requirements.txt` / `requirements-video.txt` - core and optional video deps.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Optional: only needed for `main.py generate` (video creation)
pip install -r requirements-video.txt
```

The core system runs with no paid APIs. Tavily and OpenAI are optional
enhancers; without them the scout uses GDELT, free RSS feeds, and built-in
sample stories, plus template-based script generation.

## Set Up `.env`

Copy the example and fill in your Buffer details:

```bash
cp .env.example .env
```

```bash
# Required only for publishing. Get a key at https://publish.buffer.com/settings/api
BUFFER_ACCESS_TOKEN=your_buffer_api_key
BUFFER_PROFILE_IDS=channel_id_1,channel_id_2
BUFFER_ORGANIZATION_ID=

# Automation behavior
REVIEW_MIN_SCORE=8.0     # only stories scoring >= this reach your review queue
AUTO_APPROVE_SCORE=8.5
AUTO_PUBLISH=false
```

## Commands

### Scout

```bash
python3 main.py scout
```

Outputs (per run id):

- `data/raw/<run-id>-ranked-source-stories.json`
- `reports/<run-id>-soccer-content-opportunities.json`
- `reports/<run-id>-soccer-content-opportunities.md`
- `reports/<run-id>-buffer-approval-template.json`

### Review (web dashboard - one-click approve)

```bash
python3 main.py dashboard      # opens http://localhost:8770
```

A local web page to **preview each short and Approve/Reject in one click**. It
shows the generated video, hook, caption, script, score, and copyright risk for
every post, and writes your decisions straight back into the approval file.
Switch between runs with the buttons at the top. Runs locally only (no data
leaves your machine); use `--port` to change the port or `--no-open` to skip
auto-opening the browser.

Each card also has a **"Publish to YouTube"** button that posts that short live
through Buffer (with a confirmation). The toolbar has **Generate / Upload /
Publish (dry-run)** buttons to run those steps for the whole queue.

#### Always-on dashboard (auto-start at login)

Install the included LaunchAgent so `http://localhost:8770` is always running:

```bash
cp deploy/com.worldsoccerview.dashboard.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.worldsoccerview.dashboard.plist
```

It restarts on crash and starts at login. Stop / uninstall:

```bash
launchctl unload ~/Library/LaunchAgents/com.worldsoccerview.dashboard.plist
rm ~/Library/LaunchAgents/com.worldsoccerview.dashboard.plist
```

Security: this is localhost-only. Do **not** expose it to the internet without
adding authentication - the Publish button can post to your channel.

### Review (terminal)

```bash
python3 main.py review
```

Interactive CLI alternative. For each post it shows the title, score, why it
matters, hook, and script, then lets you choose: **A** approve, **R** reject,
**S** skip, **E** edit script, **Q** quit. Decisions are saved back to the
approval file. Defaults to the latest approval file in `reports/` (override with
`--approval-file PATH`).

### Generate Videos

```bash
python3 main.py generate            # build videos for approved posts
python3 main.py generate --preview  # render one viral-style sample (Cape Verde vs Spain)
```

Generates fast, story-driven vertical (1080x1920) shorts - **not** report cards:

- A dramatic hook in the first ~2 seconds.
- Voiceover narration (macOS `say`, when available) with captions synced to it.
- Short caption chunks (viral-Shorts style), quick "cuts" via changing accents.
- Simple soccer graphic cards (matchup, scoreline) and a small watermark.
- Background music ducked under the voice (from `assets/music`, if present).
- Cinematic dark background as a fallback; prefers clips from `assets/clips`.

Reads **only** the `public_content` of each post. Internal review fields
(opportunity score, copyright risk, posting recommendation, source links, etc.)
are never rendered:

- `sanitize_video_text()` strips internal labels from any text.
- Before export, all on-screen text is scanned; if review metadata is detected,
  generation **fails** with "Blocked internal review metadata from appearing in
  video." instead of leaking it.

Videos and a matching `.srt` go to `videos/`. Uses only safe assets
(text/graphics, royalty-free music/clips you add) - never copyrighted match
footage. If video dependencies are missing it prints install instructions
instead of crashing.

### Upload Videos (public URLs)

```bash
python3 main.py upload            # uploads to GitHub Releases, writes video_url back
python3 main.py upload --dry-run  # show the plan, upload nothing, change nothing
```

Buffer needs a publicly reachable `video_url`. This command uploads each post's
local `video_path` to a GitHub Release (tag `wsv-media` by default) and writes
the resulting public download URL into the approval file's `video_url`.

Auth: uses the GitHub CLI (`gh`) if installed and authenticated, otherwise a
`GITHUB_TOKEN` from `.env` (needs `repo` / `contents: write` scope). The
repository must be **public** for Buffer to fetch the asset URL.

### Dry-Run Publish (default)

```bash
python3 main.py publish --dry-run
```

Reads the approval file and shows exactly what would be posted for each
`"approved": true` item. Publishing is **dry-run by default** - it will not call
Buffer unless you pass `--execute`.

### Real Publish

```bash
python3 main.py publish --execute
```

Posts approved items to Buffer. Each post needs a public `video_url` (see
[Buffer notes](#notes-on-buffer)). Posts with only a local `video_path` are
skipped with a clear message rather than failing.

### List Buffer Channels

```bash
python3 main.py profiles
```

Lists your connected Buffer channels. Use the returned `id` values in
`BUFFER_PROFILE_IDS` or in a post's `profile_ids`.

## Continuous Worker (manual approval, runs live)

For a hands-off "always running" setup where **you approve on the site** and the
rest happens automatically:

```bash
python3 main.py worker
```

It loops forever and:
1. Scouts new stories on a schedule (`WORKER_SCOUT_MIN`, default 180 min).
2. For every post you **approved in the dashboard** (and not yet published):
   generates the video → uploads to a public URL → **publishes live** through
   Buffer, then marks it `published` so it never reposts.

It **never auto-approves** - approval is only via `python3 main.py dashboard`.
Logs to `data/worker.log`. Tune with `WORKER_POLL_SEC` / `WORKER_SCOUT_MIN`.

### Always-on worker + dashboard (auto-start at login)

```bash
cp deploy/com.worldsoccerview.dashboard.plist ~/Library/LaunchAgents/
cp deploy/com.worldsoccerview.worker.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.worldsoccerview.dashboard.plist
launchctl load ~/Library/LaunchAgents/com.worldsoccerview.worker.plist
```

Now the dashboard is always at `http://localhost:8770` and the worker runs
continuously. Approve a short on the site and it goes live within ~a minute.
Stop / uninstall either with `launchctl unload <plist>` then `rm` it.

Duplicate protection: once a post is published it's marked `published` and is
skipped everywhere (worker, CLI, and dashboard button) unless forced.

## Daily Automation

```bash
python3 run_daily.py
```

- **Manual mode** (`AUTO_PUBLISH=false`, default): scouts and builds the approval
  queue, then stops and prints how to review and dry-run publish. Nothing is
  published automatically.
- **Auto mode** (`AUTO_PUBLISH=true`): scouts, auto-approves only stories that
  meet **all** of: score >= `AUTO_APPROVE_SCORE`, `copyright_risk` = low, a
  script exists, and a video was generated (or a `video_url` is present). Then it
  generates videos, uploads them to GitHub Releases for public URLs, and
  publishes. Everything is logged to `data/run-daily-<run-id>.log`. If GitHub
  upload credentials are missing, the upload step is skipped and posts without a
  public URL are skipped at publish time (never force-posted).

### Schedule With cron

```cron
0 8 * * * cd /path/to/WorldSoccerView19 && /path/to/WorldSoccerView19/.venv/bin/python run_daily.py >> data/cron.log 2>&1
```

### Schedule With GitHub Actions

Add `.github/workflows/daily.yml` and set repository secrets
(`BUFFER_ACCESS_TOKEN`, `BUFFER_PROFILE_IDS`, etc.):

```yaml
name: Daily Soccer Content
on:
  schedule:
    - cron: "0 8 * * *"
  workflow_dispatch:
jobs:
  run:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install -r requirements.txt -r requirements-video.txt
      - run: python3 run_daily.py
        env:
          BUFFER_ACCESS_TOKEN: ${{ secrets.BUFFER_ACCESS_TOKEN }}
          BUFFER_PROFILE_IDS: ${{ secrets.BUFFER_PROFILE_IDS }}
          BUFFER_ORGANIZATION_ID: ${{ secrets.BUFFER_ORGANIZATION_ID }}
          AUTO_APPROVE_SCORE: "8.5"
          AUTO_PUBLISH: "false"
```

Keep `AUTO_PUBLISH=false` until you have a step that hosts the generated videos
at public URLs (Buffer requires a public `video_url`).

## Approval File Format

Each post in `reports/<run-id>-buffer-approval-template.json` separates private
review data from publishable content. Only `public_content` is ever used to build
the video and the Buffer post:

```json
{
  "id": "2026-06-16-daily-01",
  "approved": false,
  "event_title": "",
  "profile_ids": [],
  "review_metadata": {
    "opportunity_score": 0,
    "copyright_risk": "",
    "source_links": [],
    "posting_recommendation": ""
  },
  "public_content": {
    "hook": "",
    "title": "",
    "script": "",
    "caption": "",
    "hashtags": [],
    "video_url": "",
    "video_path": "",
    "thumbnail_url": "",
    "scheduled_at": ""
  }
}
```

Add background music to `assets/music/` and b-roll to `assets/clips/` to enrich
generated videos (royalty-free / safe sources only).

### Voiceover, B-roll, And Music

**Voiceover (ElevenLabs preferred):** for the natural, trending AI-voiceover
sound, set an ElevenLabs key. It falls back to the on-device macOS voice if unset.

```bash
ELEVENLABS_API_KEY=...                       # https://elevenlabs.io (free tier)
ELEVENLABS_VOICE_ID=pNInz6obpgDQGcFmaJgB     # "Adam" by default; pick any voice id
ELEVENLABS_MODEL=eleven_multilingual_v2
VOICEOVER_VOICE=Samantha                     # fallback macOS voice (see: say -v '?')
VOICEOVER_RATE=188
```

**B-roll / photos (Pexels, royalty-free):** set a Pexels key and the generator
auto-fetches portrait soccer footage/photos and lays your captions over them.
Anything you drop into `assets/clips/` and `assets/images/` is used first.

```bash
PEXELS_API_KEY=...   # https://www.pexels.com/api/ (free)
```

**Music (tiered by story type):** drop royalty-free tracks into the matching
`assets/music/<tier>/` folder. The generator auto-picks a track by the story's
tier and ducks it under the voice (voice 100%, music ~15-20%).

- `assets/music/tier1/` - World Cup / Club World Cup / international (Brazilian / cinematic phonk, energy 8)
- `assets/music/tier2/` - shock upsets / underdogs / historic (dark / aggressive phonk, energy 9)
- `assets/music/tier3/` - transfers / Fabrizio / breaking news (fast trap, energy 7)
- `assets/music/tier4/` - player stories / legacies / comebacks / injuries (emotional / piano trap, energy 6)

Tracks placed directly in `assets/music/` are used as a fallback for any tier.

```bash
MUSIC_VOLUME=0.18
# MUSIC_FILE=assets/music/track.mp3   # pin one track for all videos
```

### Video Style

Football storytelling with football-edit pacing - not documentary, not
slideshow. A dramatic hook in the first ~3 seconds (over footage), voiceover
that starts immediately, and a **new visual every ~1.7 seconds** (footage,
photos, score graphics) cycling through your b-roll. Hook/score/end render as
overlays over footage; static cards are only a no-media fallback. Up to 60s.

> Copyright note: do **not** use copyrighted "trending" songs or clips - they
> cause YouTube Content ID claims/strikes and defeat this project's
> copyright-safe design. Pexels media and royalty-free music (YouTube Audio
> Library, Pixabay, Uppbeat, Chosic) are safe and give the same trending *style*.

## Scoring And Filtering

Story scoring lives in `scoring.py` and is **World Cup-first**: World Cup content
ranks highest, then shock upsets/underdogs, niche global stories, big-name
players, and finally transfers/MLS/club news. Tracked national teams get a boost,
and an extra boost when mentioned in a World Cup context. Edit `KEYWORD_WEIGHTS`
and `WORLD_CUP_TEAMS_TO_TRACK` to tune.

- **Soccer only.** Non-soccer sports (cricket, NFL, NBA, MLB, NHL, tennis, golf,
  rugby, motorsport, combat sports, etc.) are dropped entirely via
  `EXCLUDED_SPORT_TERMS`. Matching uses word boundaries, so soccer terms like
  "football", "Boxing Day", and "knockout stage" are never wrongly excluded.
- **Review threshold.** Only stories scoring >= `REVIEW_MIN_SCORE` (default 8.0)
  reach the review/approval queue. The full JSON/Markdown reports still list
  everything found, so nothing is lost - only the actionable queue is filtered.

## Safety And Copyright

- Never reposts copyrighted match clips or broadcast footage.
- Generated videos use only text cards, bullet points, captions, and a
  watermark - original, transformative content.
- Nothing publishes unless `approved: true`, or (in auto mode) the story passes
  the score + low-risk + script + video checks.
- `--dry-run` is always supported and is the publish default.

## Notes On Buffer

This integration uses Buffer's GraphQL API (`https://api.buffer.com`) with a
personal API key in `BUFFER_ACCESS_TOKEN`. Buffer's legacy REST API
(`api.bufferapp.com/1`) is deprecated and no longer issues working tokens.

- If Buffer returns 401, you'll see:
  "Buffer authentication failed. Regenerate your API key at
  publish.buffer.com/settings/api and update .env."
- Video posts require a publicly reachable `video_url` (optional
  `thumbnail_url`). The API does not accept local file uploads, so generated
  local MP4s must be uploaded somewhere public and referenced via `video_url`.
- The API token is read from `.env` and is never printed in logs.
