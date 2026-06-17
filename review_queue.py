"""Interactive manual review for World Soccer View approval queues.

Walks through each post in a Buffer approval file and lets you approve, reject,
skip, edit the script, or quit. Decisions are saved back to the same JSON file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

MENU = "[A]pprove  [R]eject  [S]kip  [E]dit script  [Q]uit"


def run_review(approval_file: str | Path) -> int:
    """Run the interactive review loop over an approval file."""

    path = Path(approval_file)
    if not path.exists():
        print(f"Approval file not found: {approval_file}")
        return 1

    payload = json.loads(path.read_text(encoding="utf-8"))
    posts = payload.get("posts", [])
    if not isinstance(posts, list) or not posts:
        print("No posts found in approval file.")
        return 0

    enrichment = _load_enrichment(path)

    print(f"Reviewing {len(posts)} posts in {path.name}")
    print("Decisions are saved automatically.\n")

    quit_early = False
    for index, post in enumerate(posts):
        extra = enrichment[index] if index < len(enrichment) else {}
        _print_post(index + 1, len(posts), post, extra)

        action = _prompt(f"{MENU}\n> ", lower=True)
        if action is None or action == "q":
            quit_early = True
            break
        if action == "a":
            post["approved"] = True
            print("-> approved\n")
        elif action == "r":
            post["approved"] = False
            print("-> rejected\n")
        elif action == "s":
            print("-> skipped\n")
        elif action == "e":
            _edit_script(post)
        else:
            print("Unrecognized choice, skipping.\n")

        _save(path, payload)

    _save(path, payload)
    approved = sum(1 for post in posts if bool(post.get("approved")))
    print(f"\nReview {'stopped early' if quit_early else 'complete'}. Approved: {approved}/{len(posts)}.")
    print(f"Saved to {path}")
    print("Next: python3 main.py generate   then   python3 main.py publish --dry-run")
    return 0


def _print_post(position: int, total: int, post: dict[str, Any], extra: dict[str, Any]) -> None:
    import approval as ap

    title = post.get("event_title") or ap.public_field(post, "title", "") or "(untitled)"
    score = ap.review_field(post, "opportunity_score", extra.get("opportunity_score", "?"))
    risk = ap.review_field(post, "copyright_risk", extra.get("copyright_risk", "?"))
    why = extra.get("why_people_care", "")
    hook = ap.public_field(post, "hook", "") or (extra.get("hooks") or [""])[0]
    script = ap.public_field(post, "script", "") or extra.get("voiceover_script", "")
    approved = "APPROVED" if post.get("approved") else "not approved"

    print("=" * 64)
    print(f"Post {position}/{total}  [{approved}]")
    print(f"Title : {title}")
    print(f"Score : {score}/10    Copyright risk: {risk}")
    if why:
        print(f"\nWhy it matters:\n  {why}")
    if hook:
        print(f"\nHook:\n  {hook}")
    if script:
        print(f"\nScript:\n{_indent(script)}")
    video = ap.get_video_url(post) or ap.get_video_path(post) or "(none yet)"
    print(f"\nVideo : {video}")
    print("-" * 64)


def _edit_script(post: dict[str, Any]) -> None:
    print("Enter new script. Finish with a single line containing only 'END'.")
    print("(Press Enter on the first line with no text to keep the current script.)")
    lines: list[str] = []
    while True:
        line = _prompt("")
        if line is None:
            break
        if line.strip().upper() == "END":
            break
        if not lines and line == "":
            print("-> script unchanged\n")
            return
        lines.append(line)
    if lines:
        new_script = "\n".join(lines)
        if isinstance(post.get("public_content"), dict):
            post["public_content"]["script"] = new_script
        else:
            post["script"] = new_script
        print("-> script updated\n")
    else:
        print("-> script unchanged\n")


def _load_enrichment(approval_path: Path) -> list[dict[str, Any]]:
    """Load companion opportunities JSON for richer review context, if present."""

    name = approval_path.name.replace("-buffer-approval-template.json", "-soccer-content-opportunities.json")
    companion = approval_path.with_name(name)
    if not companion.exists():
        return []
    try:
        data = json.loads(companion.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - enrichment is best-effort.
        return []
    opportunities = data.get("opportunities")
    return opportunities if isinstance(opportunities, list) else []


def _prompt(message: str, lower: bool = False) -> str | None:
    """Read an input line. Returns None on EOF/interrupt (treated as quit)."""

    try:
        value = input(message)
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    value = value.strip()
    return value.lower() if lower else value


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def _save(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=True), encoding="utf-8")
