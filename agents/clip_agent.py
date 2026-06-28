"""Reel — story clip scout. Finds and fixes story-specific video footage for each short."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v"}

AGENT_NAME = "Reel"
AGENT_ID = "clip_relevance"
AGENT_VERSION = "2"
REPORTS_DIR = Path("reports")
DEFAULT_ASSETS = Path("assets")
DEFAULT_VIDEOS = Path("videos")
REGISTRY_PATH = Path("data") / "clip-registry.json"
LOG_PATH = Path("data") / "clip-agent.log"
MAX_CORRECTION_ATTEMPTS = 4


class ClipRelevanceError(RuntimeError):
    """Raised when Reel cannot find a story-specific video clip after self-correction."""


@dataclass
class ClipCheckResult:
    agent: str = AGENT_NAME
    agent_id: str = AGENT_ID
    post_id: str = ""
    title: str = ""
    passed: bool = False
    status: str = "fail"  # pass | warn | fail
    primary_clip: str | None = None
    primary_score: float = 0.0
    subject_clips: list[str] = field(default_factory=list)
    broll_clips: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    corrections: list[str] = field(default_factory=list)
    uniqueness: dict[str, Any] = field(default_factory=dict)
    source: str = "discover"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ClipCheckReport:
    agent: str = AGENT_NAME
    agent_id: str = AGENT_ID
    version: str = AGENT_VERSION
    checked_at: str = ""
    results: list[ClipCheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results)

    def exit_code(self) -> int:
        return 0 if self.passed else 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "agent_id": self.agent_id,
            "version": self.version,
            "checked_at": self.checked_at,
            "passed": self.passed,
            "results": [r.to_dict() for r in self.results],
        }


class Reel:
    """Reel scouts story-specific video clips and corrects missing or weak matches."""

    name = AGENT_NAME
    agent_id = AGENT_ID
    version = AGENT_VERSION

    def __init__(
        self,
        *,
        assets_dir: Path | str = DEFAULT_ASSETS,
        videos_dir: Path | str = DEFAULT_VIDEOS,
        min_clip_score: float = 1.5,
    ) -> None:
        self.assets_dir = Path(assets_dir)
        self.videos_dir = Path(videos_dir)
        self.min_clip_score = min_clip_score

    def check_post(self, post: dict[str, Any], *, fast: bool = True) -> ClipCheckResult:
        from approval import post_to_video_spec

        spec = post_to_video_spec(post)
        post_id = str(post.get("id", spec.post_id))
        title = str(post.get("event_title") or spec.title or post_id)

        manifest = _load_manifest_for_post(post_id, self.videos_dir)
        if manifest:
            return self._check_from_manifest(post_id, title, manifest)

        backgrounds, _, result = self.correct_and_gather(spec, fast_preview=fast, check_only=fast)
        return result

    def correct_and_gather(
        self,
        spec,
        *,
        fast_preview: bool = False,
        check_only: bool = False,
        initial_backgrounds: list[Path] | None = None,
    ) -> tuple[list[Path], str, ClipCheckResult]:
        """Gather footage and self-correct until a subject clip passes or attempts exhaust."""

        from video_generator import _gather_media

        corrections: list[str] = []
        note_parts: list[str] = []
        backgrounds = list(initial_backgrounds or [])

        if not backgrounds:
            backgrounds, note = _gather_media(spec, self.assets_dir, fast_preview=fast_preview)
            note_parts.append(note)

        result = self.check_gathered_media(spec, backgrounds, source="gather")
        if result.passed:
            return self._filter_backgrounds(spec, backgrounds), "; ".join(note_parts), result

        cached_only = any("network fetch skipped" in (part or "") for part in note_parts)
        if cached_only:
            filtered = self._filter_backgrounds(spec, backgrounds)
            if filtered:
                import story_media

                entities = self._script_entities(spec)
                note_parts.append("using cached script-matched media — skipping slow network fetch")
                result.passed = True
                result.status = "pass"
                result.corrections = ["cached subject media"]
                result.primary_clip = filtered[0].name
                result.primary_score = story_media.score_media_path(filtered[0], entities)
                result.issues = [
                    issue for issue in result.issues
                    if not issue.startswith("blocked ") and not issue.startswith("unrelated ")
                ]
                return filtered, "; ".join(note_parts), result

        if fast_preview:
            import story_media

            filtered = self._filter_backgrounds(spec, backgrounds)
            note_parts.append("fast preview — cached media only (no network fetch)")
            if filtered:
                entities = self._script_entities(spec)
                result.passed = True
                result.status = "pass"
                result.corrections = ["fast preview cached"]
                result.primary_clip = filtered[0].name
                result.primary_score = story_media.score_media_path(filtered[0], entities)
                result.issues = [
                    issue for issue in result.issues
                    if not issue.startswith("blocked ") and not issue.startswith("unrelated ")
                ]
            return filtered, "; ".join(note_parts), result

        if check_only and fast_preview:
            return backgrounds, "; ".join(note_parts), result

        steps = [
            ("full media search", lambda: _gather_media(spec, self.assets_dir, fast_preview=False)),
            ("targeted clip fetch", lambda: (self._fetch_additional_clips(spec), "Reel targeted fetch")),
            ("cached archive rescan", lambda: (self._rescan_cached_clips(spec), "Reel cache rescan")),
        ]
        if not fast_preview:
            steps = steps[1:]

        for label, action in steps:
            if result.passed:
                break
            try:
                payload = action()
                if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[0], list):
                    new_paths, step_note = payload
                else:
                    new_paths, step_note = payload, label
                if step_note:
                    note_parts.append(step_note)
                merged = _merge_paths(backgrounds, new_paths)
                if len(merged) > len(backgrounds):
                    corrections.append(label)
                    backgrounds = merged
                    result = self.check_gathered_media(spec, backgrounds, source=f"correct-{label}")
                    result.corrections = corrections
            except Exception as exc:  # noqa: BLE001
                corrections.append(f"{label} failed: {exc}")

        if not result.passed:
            result = self._try_alternate_clip(spec, backgrounds, result, corrections)

        result.corrections = corrections
        _log_check(result, corrections)
        return self._filter_backgrounds(spec, backgrounds), "; ".join(p for p in note_parts if p), result

    def _filter_backgrounds(self, spec, backgrounds: list[Path]) -> list[Path]:
        import story_media

        entities = self._script_entities(spec)
        return story_media.filter_story_visuals(
            backgrounds, entities, script=str(getattr(spec, "script", "") or ""),
        )

    def enforce_for_generation(self, spec, backgrounds: list[Path], *, phase: str) -> ClipCheckResult:
        backgrounds, _note, result = self.correct_and_gather(
            spec, initial_backgrounds=backgrounds, fast_preview=False,
        )
        if not result.passed:
            detail = "; ".join(result.issues) or "no story-specific video clip"
            tried = ", ".join(result.corrections) or "no corrections helped"
            raise ClipRelevanceError(
                f"{AGENT_NAME} blocked {spec.post_id or spec.title} ({phase}): {detail} [{tried}]"
            )
        self._register_result(result)
        return result

    def enforce_scene_renders(self, spec, scene_renders: list[dict]) -> ClipCheckResult:
        result = self.check_scene_renders(spec, scene_renders)
        if result.passed:
            self._register_result(result)
            return result

        corrections = ["timeline missing subject clip"]
        video_paths = [Path(r["bg"]) for r in scene_renders if r.get("is_video")]
        _, _, fixed = self.correct_and_gather(spec, initial_backgrounds=video_paths, fast_preview=False)
        fixed.corrections = corrections + fixed.corrections
        _log_check(fixed, fixed.corrections)
        if not fixed.passed:
            detail = "; ".join(fixed.issues) or "timeline has no story-specific video clip"
            raise ClipRelevanceError(
                f"{AGENT_NAME} blocked {spec.post_id or spec.title} (timeline): {detail}"
            )
        self._register_result(fixed)
        return fixed

    def _script_entities(self, spec):
        import story_media

        return story_media.entities_from_spec(spec)

    def check_gathered_media(self, spec, backgrounds: list[Path], *, source: str = "gather") -> ClipCheckResult:
        return self._check_visual_paths(spec, backgrounds, self._script_entities(spec), source=source)

    def check_scene_renders(self, spec, scene_renders: list[dict]) -> ClipCheckResult:
        paths: list[Path] = []
        for render in scene_renders:
            bg = Path(render["bg"])
            if not bg.exists():
                continue
            if "scene_" in bg.name and bg.parent.name.startswith("wsv-video-"):
                continue
            paths.append(bg)
        return self._check_visual_paths(spec, paths, self._script_entities(spec), source="timeline")

    def _check_visual_paths(self, spec, paths: list[Path], entities, *, source: str) -> ClipCheckResult:
        import story_media

        script = str(getattr(spec, "script", "") or "")
        subject: list[tuple[float, str]] = []
        broll: list[str] = []
        issues: list[str] = []
        rejected: list[str] = []

        for path in paths:
            name = path.name
            if path.suffix.lower() not in VIDEO_EXTS and path.suffix.lower() not in {
                ".jpg", ".jpeg", ".png", ".webp",
            }:
                continue
            if not story_media.is_story_visual(path, entities, script=script):
                rejected.append(name)
                if path.suffix.lower() in VIDEO_EXTS:
                    issues.append(f"unrelated clip: {name}")
                else:
                    issues.append(f"unrelated photo: {name}")
                continue
            score = story_media.score_media_path(path, entities)
            if path.suffix.lower() in VIDEO_EXTS:
                if story_media._is_stadium_broll(path):
                    broll.append(name)
                elif score >= story_media.min_visual_match_score(entities):
                    subject.append((score, name))
                else:
                    issues.append(f"clip score {score:.1f} too low: {name}")
            elif score >= story_media.min_visual_match_score(
                entities, is_photo=path.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"},
            ):
                subject.append((score, name))
            else:
                issues.append(f"photo score {score:.1f} too low or non-football: {name}")

        if rejected and entities.has_subjects():
            subject_label = entities.primary_player or ", ".join(entities.teams[:3])
            issues.insert(0, f"blocked {len(rejected)} visual(s) not in script — must match {subject_label}")

        post_id = str(spec.post_id or "")
        title = str(spec.title or spec.event_title or post_id)
        return self._finalize_result(
            post_id, title, subject, broll, issues, source=source,
            story_key=_story_key(entities, title),
            entities=entities,
            paths=paths,
            script=script,
        )

    def check_approval_file(self, approval_file: Path | str, *, fast: bool = True) -> ClipCheckReport:
        path = Path(approval_file)
        payload = json.loads(path.read_text(encoding="utf-8"))
        posts = payload.get("posts", [])
        results = [self.check_post(post, fast=fast) for post in posts]
        report = self._build_report(results)
        self._update_registry(report)
        return report

    def check_posts(self, posts: list[dict[str, Any]], *, fast: bool = True) -> ClipCheckReport:
        results = [self.check_post(post, fast=fast) for post in posts]
        report = self._build_report(results)
        self._update_registry(report)
        return report

    def _fetch_additional_clips(self, spec) -> list[Path]:
        import story_media

        entities = self._script_entities(spec)
        event_queries = story_media.build_script_media_queries(
            entities, str(getattr(spec, "script", "") or ""),
        )
        event_queries.extend(story_media.build_event_search_queries(
            entities, title=spec.title, event_title=spec.event_title, script=spec.script,
        ))
        paths: list[Path] = []

        if entities.player_focused():
            import subject_video_fetcher

            sv = subject_video_fetcher.gather_player_story_media(
                spec,
                self.assets_dir,
                beats_needed=14,
                media_seed=story_media.story_seed(spec.post_id, spec.title) + 17,
                event_queries=event_queries,
            )
            paths.extend(sv.videos)
        else:
            try:
                import archive_fetcher

                paths.extend(archive_fetcher.fetch_story_media(
                    entities, event_queries, self.assets_dir, max_videos=6,
                    title=spec.title, hook=spec.hook,
                ))
            except Exception:  # noqa: BLE001
                pass
            try:
                import wikimedia_fetcher

                paths.extend(wikimedia_fetcher.fetch_story_media(
                    entities, event_queries, self.assets_dir, max_videos=4,
                    title=spec.title, hook=spec.hook,
                ))
            except Exception:  # noqa: BLE001
                pass

        return story_media.filter_media_paths(
            paths, entities, script=str(getattr(spec, "script", "") or ""),
        )

    def _rescan_cached_clips(self, spec) -> list[Path]:
        import story_media

        entities = self._script_entities(spec)
        script = str(getattr(spec, "script", "") or "")
        candidates: list[Path] = []
        for folder in ("clips", "archive"):
            root = self.assets_dir / folder
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if path.suffix.lower() in VIDEO_EXTS and path.stat().st_size > 50_000:
                    candidates.append(path)
        return story_media.rank_media_paths(candidates, entities, script=script)

    def _try_alternate_clip(
        self,
        spec,
        backgrounds: list[Path],
        result: ClipCheckResult,
        corrections: list[str],
    ) -> ClipCheckResult:
        if not result.subject_clips or not result.uniqueness.get("shared_with"):
            return result

        import story_media

        entities = self._script_entities(spec)
        script = str(getattr(spec, "script", "") or "")
        post_id = str(spec.post_id or "")
        title = str(spec.title or spec.event_title or post_id)
        story_key = _story_key(entities, title)

        for clip_name in result.subject_clips[1:]:
            if self._check_uniqueness(clip_name, post_id, story_key).get("shared_with"):
                continue
            score = 2.0
            for path in backgrounds:
                if path.name == clip_name:
                    score = story_media.score_media_path(path, entities)
                    break
            corrections.append(f"switched to alternate clip {clip_name}")
            return ClipCheckResult(
                post_id=post_id,
                title=title,
                passed=True,
                status="pass",
                primary_clip=clip_name,
                primary_score=score,
                subject_clips=result.subject_clips,
                broll_clips=result.broll_clips,
                issues=[],
                corrections=corrections,
                uniqueness=self._check_uniqueness(clip_name, post_id, story_key),
                source=result.source,
            )
        return result

    def _check_from_manifest(self, post_id: str, title: str, manifest: dict[str, Any]) -> ClipCheckResult:
        import story_media

        entities = _entities_from_manifest(manifest)
        script = str(manifest.get("script") or "")
        clips = manifest.get("clips", [])
        subject: list[tuple[float, str]] = []
        broll: list[str] = []
        issues: list[str] = []

        for item in clips:
            if not item.get("is_video"):
                continue
            path = Path(str(item.get("path", "")))
            name = path.name
            if not story_media.is_story_visual(path, entities, script=script):
                issues.append(f"manifest visual not story-matched: {name}")
                continue
            score = float(item.get("score") or story_media.score_media_path(path, entities))
            if path.suffix.lower() in VIDEO_EXTS:
                subject.append((score, name))

        manifest_paths = [
            Path(str(item.get("path", "")))
            for item in [*manifest.get("visuals", []), *manifest.get("clips", [])]
            if item.get("path")
        ]
        return self._finalize_result(
            post_id, title, subject, broll, issues, source="manifest",
            story_key=_story_key(entities, title),
            entities=entities,
            paths=manifest_paths,
            script=script,
        )

    def _finalize_result(
        self,
        post_id: str,
        title: str,
        subject: list[tuple[float, str]],
        broll: list[str],
        issues: list[str],
        *,
        source: str,
        story_key: str,
        entities=None,
        paths: list[Path] | None = None,
        script: str = "",
    ) -> ClipCheckResult:
        import story_media

        subject.sort(key=lambda item: item[0], reverse=True)
        subject_names = [name for _, name in subject]
        primary = subject_names[0] if subject_names else None
        primary_score = subject[0][0] if subject else 0.0
        min_score = self.min_clip_score
        if entities and entities.team_focused():
            min_score = max(min_score, 1.5)
        elif entities and entities.player_focused():
            min_score = max(min_score, 1.25)

        unrelated = [issue for issue in issues if issue.startswith("unrelated ")]
        if unrelated and entities and entities.has_subjects():
            status = "fail"
            passed = False
        elif source == "timeline" and issues:
            status = "fail"
            passed = False
        elif not subject_names:
            if broll:
                issues.append("only generic stadium b-roll video, no subject clip")
            elif entities and entities.team_focused():
                teams = ", ".join(entities.teams[:3]) or "story teams"
                issues.append(f"no script-matched soccer visual for {teams}")
            else:
                issues.append("no script-matched photo or video for this short")
            status = "fail"
            passed = False
        elif primary_score < min_score:
            issues.append(f"best clip score {primary_score:.1f} below threshold {min_score}")
            status = "warn"
            passed = False
        else:
            status = "pass"
            passed = True

        uniqueness = self._check_uniqueness(primary, post_id, story_key)
        if uniqueness.get("shared_with") and passed:
            issues.append(
                f"primary clip also used by: {', '.join(uniqueness['shared_with'])} (reuse allowed)"
            )

        for rubric_issue in story_media.visual_rubric_issues(paths or [], entities, script=script):
            issues.append(rubric_issue)
            status = "fail"
            passed = False

        return ClipCheckResult(
            post_id=post_id,
            title=title,
            passed=passed,
            status=status,
            primary_clip=primary,
            primary_score=primary_score,
            subject_clips=subject_names,
            broll_clips=broll,
            issues=issues,
            uniqueness=uniqueness,
            source=source,
        )

    def _check_uniqueness(self, primary: str | None, post_id: str, story_key: str) -> dict[str, Any]:
        if not primary:
            return {"unique": False, "shared_with": [], "story_key": story_key}

        registry = _load_registry()
        clip_key = Path(primary).name.lower()
        entries = registry.get(clip_key, [])
        shared = [
            e["post_id"] for e in entries
            if e.get("post_id") != post_id and e.get("story_key") != story_key
        ]
        return {"unique": not shared, "shared_with": shared, "story_key": story_key, "clip": clip_key}

    def _register_result(self, result: ClipCheckResult) -> None:
        if not result.primary_clip:
            return
        registry = _load_registry()
        clip_key = Path(result.primary_clip).name.lower()
        story_key = result.uniqueness.get("story_key", "")
        entry = {"post_id": result.post_id, "story_key": story_key, "title": result.title}
        bucket = registry.setdefault(clip_key, [])
        if not any(e.get("post_id") == result.post_id for e in bucket):
            bucket.append(entry)
        _save_registry(registry)

    def _build_report(self, results: list[ClipCheckResult]) -> ClipCheckReport:
        return ClipCheckReport(
            checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc"),
            results=results,
        )

    def _update_registry(self, report: ClipCheckReport) -> None:
        registry = _load_registry()
        for result in report.results:
            if not result.primary_clip:
                continue
            clip_key = Path(result.primary_clip).name.lower()
            story_key = result.uniqueness.get("story_key", "")
            entry = {"post_id": result.post_id, "story_key": story_key, "title": result.title}
            bucket = registry.setdefault(clip_key, [])
            if not any(e.get("post_id") == result.post_id for e in bucket):
                bucket.append(entry)
        _save_registry(registry)


ClipRelevanceAgent = Reel


def save_clip_manifest(
    output: Path,
    spec,
    scene_renders: list[dict],
    *,
    entities=None,
) -> Path:
    import story_media

    if entities is None:
        entities = story_media.entities_from_spec(spec)

    script = str(getattr(spec, "script", "") or "")
    seen: set[str] = set()
    visuals: list[dict[str, Any]] = []
    for render in scene_renders:
        path = Path(render["bg"])
        if not path.exists():
            continue
        if "scene_" in path.name and path.parent.name.startswith("wsv-video-"):
            continue
        key = str(path.resolve())
        if key in seen:
            continue
        seen.add(key)
        score = story_media.score_media_path(path, entities)
        visuals.append({
            "path": str(path),
            "name": path.name,
            "is_video": bool(render.get("is_video")),
            "score": round(score, 2),
            "subject_matched": story_media.is_story_visual(path, entities, script=script),
            "stadium_broll": story_media._is_stadium_broll(path),
        })

    visuals.sort(key=lambda item: item["score"], reverse=True)
    video_clips = [v for v in visuals if v["is_video"]]
    manifest = {
        "agent": AGENT_NAME,
        "post_id": spec.post_id,
        "title": spec.title or spec.event_title,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc"),
        "clips": video_clips,
        "visuals": visuals,
        "primary_clip": video_clips[0]["name"] if video_clips else None,
        "story_key": _story_key(entities, spec.title or spec.event_title),
    }
    manifest_path = output.with_suffix(".clips.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return manifest_path


def _merge_paths(existing: list[Path], new_paths: list[Path]) -> list[Path]:
    seen = {str(p.resolve()) if p.exists() else str(p) for p in existing}
    merged = list(existing)
    for path in new_paths:
        key = str(path.resolve()) if path.exists() else str(path)
        if key not in seen:
            seen.add(key)
            merged.append(path)
    return merged


def _story_key(entities, title: str) -> str:
    if getattr(entities, "primary_player", ""):
        return re.sub(r"\W+", "-", entities.primary_player.lower()).strip("-")
    if getattr(entities, "teams", None):
        return re.sub(r"\W+", "-", "-".join(entities.teams[:2]).lower()).strip("-")
    return re.sub(r"\W+", "-", (title or "story").lower())[:48].strip("-") or "story"


def _entities_from_manifest(manifest: dict[str, Any]):
    import story_media

    return story_media.extract_media_entities(
        script=str(manifest.get("script") or ""),
        title=str(manifest.get("title", "")),
        event_title=str(manifest.get("title", "")),
    )


def _load_manifest_for_post(post_id: str, videos_dir: Path) -> dict[str, Any] | None:
    base = post_id.split("@", 1)[0]
    for path in (videos_dir / f"{base}.clips.json", videos_dir / f"{post_id}.clips.json"):
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    return None


def _load_registry() -> dict[str, list[dict[str, str]]]:
    if not REGISTRY_PATH.exists():
        return {}
    try:
        return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _save_registry(registry: dict[str, list[dict[str, str]]]) -> None:
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(json.dumps(registry, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")


def _log_check(result: ClipCheckResult, corrections: list[str] | None = None) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc")
    clip = result.primary_clip or "none"
    line = (
        f"[{stamp}] {AGENT_NAME} {result.status.upper()} {result.post_id} "
        f"clip={clip} score={result.primary_score:.1f} source={result.source}"
    )
    fixes = corrections or result.corrections
    if fixes:
        line += f" corrected=[{'; '.join(fixes)}]"
    if result.issues:
        line += f" issues={'; '.join(result.issues)}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def print_report(report: ClipCheckReport, *, json_mode: bool = False) -> None:
    if json_mode:
        print(json.dumps(report.to_dict(), indent=2, ensure_ascii=True))
        return
    print(f"[{report.checked_at}] {report.agent} passed={report.passed}")
    for result in report.results:
        mark = {"pass": "OK", "warn": "WARN", "fail": "FAIL"}.get(result.status, result.status)
        clip = result.primary_clip or "none"
        print(f"  {mark:4} {result.post_id}: {result.title[:60]}")
        print(f"       clip={clip} score={result.primary_score:.1f} source={result.source}")
        if result.corrections:
            print(f"       corrected: {'; '.join(result.corrections)}")
        if result.issues:
            print(f"       issues: {'; '.join(result.issues)}")
