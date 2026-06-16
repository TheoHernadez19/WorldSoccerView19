# World Soccer View Automation

Runnable Python automation for finding viral soccer stories, generating YouTube Shorts packages, saving everything for review, and publishing approved videos through Buffer.

## What It Does

- Searches the internet for soccer stories from the last 24 hours.
- Prioritizes FIFA World Cup moments, emotional stories, fights, mistakes, celebrations, underdogs, unusual moments, transfer news, and controversies.
- Generates Shorts-ready packages:
  - Opportunity score
  - Event title
  - Source links
  - What happened
  - Why people care
  - Viral potential
  - Copyright risk and safer production plan
  - Best content angle
  - 3 hooks
  - 30 second voiceover script
  - YouTube Shorts title
  - Caption
  - Hashtags
  - Posting recommendation
- Saves Markdown reports, JSON data, raw source stories, and Buffer approval templates.
- Posts only approved videos through Buffer.

## Files

- `main.py` - CLI entry point for scouting, Buffer profile lookup, and publishing.
- `youtube.py` - Content opportunity model, AI generation, fallback templates, and report saving.
- `buffer.py` - Buffer API client and approved-post publisher.
- `requirements.txt` - Python dependencies.
- `README.md` - Setup and usage.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file:

```bash
# Optional but recommended for better source discovery
TAVILY_API_KEY=your_tavily_key

# Optional but recommended for higher-quality scripts
OPENAI_API_KEY=your_openai_key
OPENAI_MODEL=gpt-4o-mini

# Required only when publishing through Buffer
BUFFER_ACCESS_TOKEN=your_buffer_access_token
BUFFER_PROFILE_IDS=profile_id_1,profile_id_2

# Optional defaults
MAX_RESULTS_PER_QUERY=8
MAX_OPPORTUNITIES=8
OUTPUT_DIR=reports
RAW_DIR=data/raw
```

If `TAVILY_API_KEY` is not set, the automation falls back to GDELT's public news API. If `OPENAI_API_KEY` is not set, it still runs and creates template-based opportunities from the discovered stories.

## Run Daily Scouting

```bash
python main.py scout
```

Outputs:

- `data/raw/<run-id>-ranked-source-stories.json`
- `reports/<run-id>-soccer-content-opportunities.json`
- `reports/<run-id>-soccer-content-opportunities.md`
- `reports/<run-id>-buffer-approval-template.json`

You can control the run:

```bash
python main.py scout --max-results-per-query 10 --max-opportunities 8 --run-id 2026-06-16-daily
```

## Approve Videos For Buffer

Open the generated approval template:

```json
{
  "id": "2026-06-16-daily-01",
  "approved": false,
  "event_title": "Example story",
  "title": "Example Shorts title",
  "text": "Caption and hashtags",
  "video_path": "",
  "video_url": "",
  "thumbnail_path": "",
  "profile_ids": [],
  "scheduled_at": ""
}
```

For each video you want to publish:

1. Set `approved` to `true`.
2. Add either `video_url` or `video_path`.
3. Add `profile_ids`, or set `BUFFER_PROFILE_IDS` in `.env`.
4. Optionally set `scheduled_at`. Leave it blank to post immediately.

Run a dry run first:

```bash
python main.py publish --approval-file reports/<run-id>-buffer-approval-template.json --dry-run
```

Publish approved posts:

```bash
python main.py publish --approval-file reports/<run-id>-buffer-approval-template.json
```

## List Buffer Profiles

```bash
python main.py profiles
```

Use the returned profile `id` values in `BUFFER_PROFILE_IDS` or inside an approval file.

## Schedule It Daily

Cron example for 8 AM local time:

```cron
0 8 * * * cd /path/to/WorldSoccerView19 && /path/to/WorldSoccerView19/.venv/bin/python main.py scout >> logs/scout.log 2>&1
```

Create the `logs` directory before enabling the cron job:

```bash
mkdir -p logs
```

## Copyright-Safe Production Guidance

For World Cup or major-event clips, avoid direct reposts of broadcast footage unless you have rights. The generated reports intentionally suggest transformative formats:

- Player photo plus voiceover
- Match stat card
- Map and country context
- Timeline graphic
- Tactical board animation
- Headline collage with commentary
- Historical comparison
- Opinion or educational explainer

This keeps the account focused on original content and lowers takedown risk.

## Notes On Buffer Video Posting

Buffer API capabilities vary by account, profile type, and media source. The publisher supports both `video_url` and local `video_path` fields. If Buffer rejects local uploads for your account, upload the video to a publicly reachable asset URL and use `video_url` in the approval template.
