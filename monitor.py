"""Health checks for the World Soccer View pipeline.

Runs one snapshot or loops forever, watching worker/dashboard/generate,
approval queue progress, and recent log errors.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv() -> bool:
        return False

REPORTS_DIR = Path("reports")
LOG_PATH = Path("data") / "monitor.log"
STATUS_PATH = Path("data") / "monitor-status.json"

_ERROR_MARKERS = (
    "error",
    "failed",
    "exception",
    "traceback",
    "quota exceeded",
    "read timed out",
    "connection refused",
    "address already in use",
)


@dataclass
class CheckResult:
    name: str
    status: str  # ok | warn | fail | info
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class MonitorSnapshot:
    checked_at: str
    overall: str  # ok | warn | fail
    checks: list[CheckResult] = field(default_factory=list)

    def exit_code(self) -> int:
        if self.overall == "fail":
            return 1
        return 0


def run_monitor(
    *,
    expect_worker: bool,
    expect_dashboard: bool,
    dashboard_port: int,
    stale_generate_min: int,
    stale_worker_min: int,
) -> MonitorSnapshot:
    load_dotenv()
    checks: list[CheckResult] = []

    worker_pids = _find_pids(r"main\.py worker")
    dashboard_pids = _find_pids(r"main\.py dashboard")
    generate_pids = _find_pids(r"main\.py generate")

    checks.append(_process_check("worker", worker_pids, expect_worker))
    checks.append(_process_check("dashboard", dashboard_pids, expect_dashboard))
    checks.append(_dashboard_http_check(dashboard_port, expect_dashboard))
    checks.append(_process_check("generate", generate_pids, expected=False))

    checks.extend(_approval_checks())
    checks.extend(_log_checks(
        generate_pids=generate_pids,
        worker_pids=worker_pids,
        stale_generate_min=stale_generate_min,
        stale_worker_min=stale_worker_min,
    ))

    overall = _overall_status(checks)
    snapshot = MonitorSnapshot(
        checked_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc"),
        overall=overall,
        checks=checks,
    )
    return snapshot


def run_monitor_loop(
    poll_sec: int,
    *,
    expect_worker: bool,
    expect_dashboard: bool,
    dashboard_port: int,
    stale_generate_min: int,
    stale_worker_min: int,
) -> int:
    _log(f"Monitor started. poll={poll_sec}s expect_worker={expect_worker} "
         f"expect_dashboard={expect_dashboard}.")
    try:
        while True:
            snapshot = run_monitor(
                expect_worker=expect_worker,
                expect_dashboard=expect_dashboard,
                dashboard_port=dashboard_port,
                stale_generate_min=stale_generate_min,
                stale_worker_min=stale_worker_min,
            )
            _emit_snapshot(snapshot, json_mode=False)
            time.sleep(max(10, poll_sec))
    except KeyboardInterrupt:
        _log("Monitor stopped.")
    return 0


def _process_check(name: str, pids: list[int], expected: bool) -> CheckResult:
    if pids:
        detail = f"running (pid {', '.join(str(p) for p in pids)})"
        return CheckResult(name=f"process.{name}", status="ok", detail=detail, data={"pids": pids})
    if expected:
        return CheckResult(
            name=f"process.{name}",
            status="fail",
            detail="not running (expected)",
            data={"pids": []},
        )
    return CheckResult(
        name=f"process.{name}",
        status="info",
        detail="not running",
        data={"pids": []},
    )


def _dashboard_http_check(port: int, expected: bool) -> CheckResult:
    url = f"http://127.0.0.1:{port}/"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            code = response.getcode()
    except urllib.error.HTTPError as exc:
        code = exc.code
    except Exception as exc:  # noqa: BLE001
        status = "fail" if expected else "warn"
        return CheckResult(
            name="dashboard.http",
            status=status,
            detail=f"unreachable on :{port} ({exc})",
            data={"port": port, "ok": False},
        )

    if 200 <= code < 500:
        return CheckResult(
            name="dashboard.http",
            status="ok",
            detail=f"responding on :{port} (HTTP {code})",
            data={"port": port, "ok": True, "status_code": code},
        )
    status = "fail" if expected else "warn"
    return CheckResult(
        name="dashboard.http",
        status=status,
        detail=f"bad response on :{port} (HTTP {code})",
        data={"port": port, "ok": False, "status_code": code},
    )


def _approval_checks() -> list[CheckResult]:
    import approval as ap

    files = _approval_files()
    if not files:
        return [CheckResult("approval.queue", "info", "no approval files in reports/")]

    latest = files[0]
    totals = {"posts": 0, "approved": 0, "published": 0, "pending_video": 0, "pending_url": 0, "ready": 0}
    backlog_files: list[dict[str, Any]] = []

    for approval_file in files[:8]:
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        posts = payload.get("posts", [])
        file_stats = {"file": approval_file.name, "approved_unpublished": 0, "blocked": []}
        for post in posts:
            totals["posts"] += 1
            if post.get("approved"):
                totals["approved"] += 1
            if post.get("published"):
                totals["published"] += 1
            if not post.get("approved") or post.get("published"):
                continue
            file_stats["approved_unpublished"] += 1
            post_id = str(post.get("id", ""))
            has_video = bool(ap.get_video_path(post)) and Path(ap.get_video_path(post)).exists()
            has_url = bool(ap.get_video_url(post))
            if not has_video:
                totals["pending_video"] += 1
                file_stats["blocked"].append({"id": post_id, "stage": "needs_video"})
            elif not has_url:
                totals["pending_url"] += 1
                file_stats["blocked"].append({"id": post_id, "stage": "needs_upload"})
            else:
                totals["ready"] += 1
        if file_stats["approved_unpublished"]:
            backlog_files.append(file_stats)

    latest_payload = json.loads(latest.read_text(encoding="utf-8"))
    latest_posts = latest_payload.get("posts", [])
    latest_approved = sum(1 for p in latest_posts if p.get("approved"))
    detail = (
        f"latest={latest.name} posts={len(latest_posts)} approved={latest_approved} | "
        f"backlog: {totals['pending_video']} need video, "
        f"{totals['pending_url']} need upload, {totals['ready']} ready to publish"
    )
    status = "warn" if totals["pending_video"] or totals["pending_url"] else "ok"
    return [
        CheckResult(
            name="approval.queue",
            status=status,
            detail=detail,
            data={"latest_file": latest.name, "totals": totals, "backlog_files": backlog_files},
        )
    ]


def _log_checks(
    *,
    generate_pids: list[int],
    worker_pids: list[int],
    stale_generate_min: int,
    stale_worker_min: int,
) -> list[CheckResult]:
    checks: list[CheckResult] = []
    log_specs = (
        ("worker.log", Path("data") / "worker.log"),
        ("worker.out.log", Path("data") / "worker.out.log"),
        ("generate.log", Path("data") / "generate-refresh.log"),
    )

    recent_errors: list[dict[str, str]] = []
    for label, path in log_specs:
        if not path.exists():
            continue
        age_min = _file_age_minutes(path)
        tail = _tail_lines(path, 120)
        for line in tail:
            lower = line.lower()
            if not any(marker in lower for marker in _ERROR_MARKERS):
                continue
            if _log_line_too_old(line, max_age_hours=6):
                continue
            if label == "generate.log" and "elevenlabs quota exceeded" in lower:
                recent_errors.append({"log": label, "line": line.strip(), "severity": "info"})
                continue
            recent_errors.append({"log": label, "line": line.strip()})

        if label == "generate.log" and generate_pids and age_min is not None and age_min > stale_generate_min:
            checks.append(CheckResult(
                name="generate.stale",
                status="warn",
                detail=f"generate running but {path.name} unchanged for {age_min:.0f}m",
                data={"age_minutes": age_min, "pids": generate_pids},
            ))

    if worker_pids:
        worker_path = Path("data") / "worker.log"
        age_min = _file_age_minutes(worker_path)
        has_backlog = _has_approved_backlog()
        if age_min is not None and age_min > stale_worker_min and has_backlog:
            checks.append(CheckResult(
                name="worker.stale",
                status="warn",
                detail=f"worker running with backlog but worker.log quiet for {age_min:.0f}m",
                data={"age_minutes": age_min, "pids": worker_pids},
            ))
        elif age_min is not None and age_min > stale_worker_min * 3:
            checks.append(CheckResult(
                name="worker.stale",
                status="info",
                detail=f"worker.log quiet for {age_min:.0f}m (no backlog)",
                data={"age_minutes": age_min, "pids": worker_pids},
            ))

    if recent_errors:
        hard = [e for e in recent_errors if e.get("severity") != "info"]
        soft = [e for e in recent_errors if e.get("severity") == "info"]
        if hard:
            unique = hard[-6:]
            detail = "; ".join(f"{item['log']}: {item['line'][:120]}" for item in unique)
            checks.append(CheckResult(
                name="logs.recent_errors",
                status="warn",
                detail=detail,
                data={"errors": unique},
            ))
        if soft:
            detail = "; ".join(f"{item['log']}: {item['line'][:120]}" for item in soft[-3:])
            checks.append(CheckResult(
                name="logs.elevenlabs_quota",
                status="info",
                detail=detail,
                data={"notes": soft[-3:]},
            ))
        if not hard and not soft:
            checks.append(CheckResult("logs.recent_errors", "ok", "no recent error markers in tail"))
    else:
        checks.append(CheckResult("logs.recent_errors", "ok", "no recent error markers in tail"))

    return checks


def _overall_status(checks: list[CheckResult]) -> str:
    if any(c.status == "fail" for c in checks):
        return "fail"
    if any(c.status == "warn" for c in checks):
        return "warn"
    return "ok"


def _log_line_too_old(line: str, *, max_age_hours: float) -> bool:
    match = re.search(r"\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) utc\]", line)
    if not match:
        return False
    try:
        stamp = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return False
    age_hours = (datetime.now(timezone.utc) - stamp).total_seconds() / 3600.0
    return age_hours > max_age_hours


def _has_approved_backlog() -> bool:
    for approval_file in _approval_files()[:8]:
        payload = json.loads(approval_file.read_text(encoding="utf-8"))
        for post in payload.get("posts", []):
            if post.get("approved") and not post.get("published"):
                return True
    return False


def _approval_files() -> list[Path]:
    if not REPORTS_DIR.exists():
        return []
    return sorted(
        REPORTS_DIR.glob("*-buffer-approval-template.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _find_pids(pattern: str) -> list[int]:
    try:
        result = subprocess.run(
            ["pgrep", "-f", pattern],
            capture_output=True,
            text=True,
            check=False,
        )
    except Exception:  # noqa: BLE001
        return []
    pids: list[int] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            pids.append(int(line))
    return pids


def _file_age_minutes(path: Path) -> float | None:
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    return max(0.0, (time.time() - mtime) / 60.0)


def _tail_lines(path: Path, count: int) -> list[str]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return []
    return lines[-count:]


def _emit_snapshot(snapshot: MonitorSnapshot, *, json_mode: bool) -> None:
    payload = {
        "checked_at": snapshot.checked_at,
        "overall": snapshot.overall,
        "checks": [asdict(c) for c in snapshot.checks],
    }
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATUS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")

    if json_mode:
        print(json.dumps(payload, indent=2, ensure_ascii=True))
        return

    icon = {"ok": "OK", "warn": "WARN", "fail": "FAIL", "info": "INFO"}
    print(f"[{snapshot.checked_at}] overall={snapshot.overall.upper()}")
    for check in snapshot.checks:
        print(f"  {icon.get(check.status, check.status):4} {check.name}: {check.detail}")
    _log(f"overall={snapshot.overall} checks={len(snapshot.checks)}")


def _log(message: str) -> None:
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S utc")
    line = f"[{stamp}] {message}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor World Soccer View pipeline health.")
    parser.add_argument("--poll", type=int, default=0, help="Loop every N seconds (0 = one shot)")
    parser.add_argument("--json", action="store_true", help="Print JSON snapshot to stdout")
    parser.add_argument("--expect-worker", action="store_true", help="Fail when worker is not running")
    parser.add_argument("--expect-dashboard", action="store_true", help="Fail when dashboard is not running")
    parser.add_argument("--port", type=int, default=int(os.getenv("DASHBOARD_PORT", "8770")))
    parser.add_argument("--stale-generate-min", type=int, default=int(os.getenv("MONITOR_STALE_GENERATE_MIN", "45")))
    parser.add_argument("--stale-worker-min", type=int, default=int(os.getenv("MONITOR_STALE_WORKER_MIN", "30")))
    args = parser.parse_args()

    if args.poll > 0:
        return run_monitor_loop(
            args.poll,
            expect_worker=args.expect_worker,
            expect_dashboard=args.expect_dashboard,
            dashboard_port=args.port,
            stale_generate_min=args.stale_generate_min,
            stale_worker_min=args.stale_worker_min,
        )

    snapshot = run_monitor(
        expect_worker=args.expect_worker,
        expect_dashboard=args.expect_dashboard,
        dashboard_port=args.port,
        stale_generate_min=args.stale_generate_min,
        stale_worker_min=args.stale_worker_min,
    )
    _emit_snapshot(snapshot, json_mode=args.json)
    return snapshot.exit_code()


if __name__ == "__main__":
    raise SystemExit(main())
