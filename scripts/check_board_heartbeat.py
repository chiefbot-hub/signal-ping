#!/usr/bin/env python3
"""Zero-token GitHub Actions watchdog for board_heartbeat.json (two-layer monitoring).

Layer 1 (Dead Man's Switch):
  Checks `script_heartbeat_utc` in `board_heartbeat.json`. If the main Google Apps Script
  (`白板自動按鈴小幫手`) has not checked in for > SCRIPT_THRESHOLD_MINUTES (default 15),
  opens/updates a deduplicated GitHub Issue.

Layer 2 (Board Stall Guard):
  Checks each board in `board_heartbeat.json` where `waiting_for` is not `none`/`YP`:
  - If `now - last_doc_edit_utc > BOARD_THRESHOLD_MINUTES` (default 16 min):
    1) Auto re-ping `signal.json` AT MOST ONCE per `(doc, last_doc_edit_utc)`, enforcing
       >= 65 seconds gap from the last `signal.json` commit.
    2) If already re-pinged and > ESCALATE_AFTER_REPING_MINUTES (default 15 min) have
       elapsed since that re-ping with no board update, open/update a GitHub alert Issue
       and send ONE escalation ping to Muse to notify YP.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TW_TZ = timezone(timedelta(hours=8))
DEADMAN_ISSUE_TITLE = "[signal-ping] 白板巡邏小幫手失聯告警（死人開關）"
STALL_ISSUE_TITLE = "[signal-ping] 白板逾時未接球告警（>15分鐘）"
MIN_REPING_GAP_SECONDS = 65


def parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def run_git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def github_api(
    token: str,
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "signal-ping-heartbeat-watchdog",
            **({"Content-Type": "application/json; charset=utf-8"} if body is not None else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"GitHub API {method} {url} -> HTTP {exc.code}: {err_body}") from exc
    except Exception as exc:
        raise RuntimeError(f"GitHub API {method} {url} failed: {exc}") from exc


def find_open_issue(token: str, repo: str, title: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode({"state": "open", "per_page": "50"})
    url = f"https://api.github.com/repos/{repo}/issues?{params}"
    items = github_api(token, "GET", url)
    if not isinstance(items, list):
        return None
    for item in items:
        if "pull_request" in item:
            continue
        if item.get("title") == title:
            return item
    return None


def upsert_issue(token: str, repo: str, title: str, body: str) -> int:
    existing = find_open_issue(token, repo, title)
    if existing:
        number = int(existing["number"])
        url = f"https://api.github.com/repos/{repo}/issues/{number}"
        github_api(token, "PATCH", url, {"body": body})
        print(f"ISSUE_UPDATED title={title!r} number={number}")
        return number
    url = f"https://api.github.com/repos/{repo}/issues"
    created = github_api(token, "POST", url, {"title": title, "body": body})
    number = int(created["number"])
    print(f"ISSUE_CREATED title={title!r} number={number}")
    return number


def close_issue_if_open(token: str, repo: str, title: str, comment: str) -> int | None:
    existing = find_open_issue(token, repo, title)
    if not existing:
        return None
    number = int(existing["number"])
    github_api(
        token,
        "POST",
        f"https://api.github.com/repos/{repo}/issues/{number}/comments",
        {"body": comment},
    )
    github_api(
        token,
        "PATCH",
        f"https://api.github.com/repos/{repo}/issues/{number}",
        {"state": "closed"},
    )
    print(f"ISSUE_CLOSED title={title!r} number={number}")
    return number


def get_recent_signal_commits(repo_dir: Path, limit: int = 30) -> list[tuple[str, datetime, str]]:
    """Return list of (sha, commit_dt, subject) for recent signal.json commits."""
    try:
        out = run_git(repo_dir, "log", f"-n{limit}", "--format=%H%x1f%cI%x1f%s", "--", "signal.json")
    except Exception:
        return []
    rows: list[tuple[str, datetime, str]] = []
    for line in out.splitlines():
        parts = line.strip().split("\x1f", 2)
        if len(parts) != 3:
            continue
        dt = parse_iso_dt(parts[1])
        if dt is not None:
            rows.append((parts[0], dt, parts[2]))
    return rows


def bump_signal_via_api(
    token: str,
    repo: str,
    doc: str,
    to_role: str,
    commit_msg: str,
    now_dt: datetime,
) -> int:
    url = f"https://api.github.com/repos/{repo}/contents/signal.json"
    file_data = github_api(token, "GET", url)
    raw = base64.b64decode(file_data["content"]).decode("utf-8")
    current = json.loads(raw)
    next_seq = int(current.get("seq", 0)) + 1
    updated = {
        **current,
        "seq": next_seq,
        "updated_at": now_dt.astimezone(TW_TZ).isoformat(timespec="seconds"),
        "from": "Watchdog",
        "to": to_role,
        "doc": doc,
    }
    encoded = base64.b64encode((json.dumps(updated, ensure_ascii=False, indent=2) + "\n").encode("utf-8")).decode("ascii")
    github_api(
        token,
        "PUT",
        url,
        {
            "message": commit_msg,
            "content": encoded,
            "sha": file_data["sha"],
        },
    )
    print(f"SIGNAL_BUMPED seq={next_seq} doc={doc} to={to_role} msg={commit_msg!r}")
    return next_seq


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-token board_heartbeat.json watchdog")
    parser.add_argument("--repo-dir", type=Path, default=Path("."), help="Path to git repo")
    parser.add_argument("--heartbeat-file", type=Path, default=None, help="Path to board_heartbeat.json")
    parser.add_argument(
        "--script-threshold-minutes",
        type=float,
        default=float(os.environ.get("SCRIPT_THRESHOLD_MINUTES", "15") or "15"),
        help="Minutes before dead man's switch alerts",
    )
    parser.add_argument(
        "--board-threshold-minutes",
        type=float,
        default=float(os.environ.get("BOARD_THRESHOLD_MINUTES", "16") or "16"),
        help="Minutes before stalled board triggers auto re-ping",
    )
    parser.add_argument(
        "--escalate-after-reping-minutes",
        type=float,
        default=float(os.environ.get("ESCALATE_AFTER_REPING_MINUTES", "15") or "15"),
        help="Minutes after auto re-ping before escalating to Issue + Muse",
    )
    parser.add_argument("--now", default="", help="Override current ISO timestamp (for testing)")
    parser.add_argument("--dry-run", action="store_true", help="Do not mutate GitHub Issues or signal.json")
    parser.add_argument(
        "--issues-only",
        action="store_true",
        help="Only manage GitHub Issues (skip signal.json commits; used when token only has contents:read)",
    )
    args = parser.parse_args()

    repo_dir = args.repo_dir.resolve()
    hb_path = args.heartbeat_file.resolve() if args.heartbeat_file else (repo_dir / "board_heartbeat.json")

    now_dt = parse_iso_dt(args.now) if args.now else datetime.now(TW_TZ)
    if now_dt is None:
        print(f"ERROR: invalid --now timestamp: {args.now}", file=sys.stderr)
        return 2
    checked_iso = now_dt.astimezone(TW_TZ).isoformat(timespec="seconds")

    if not hb_path.is_file():
        print(f"OK_WAITING_FOR_FIRST_HEARTBEAT file={hb_path.name} checked_at={checked_iso}")
        return 0

    try:
        hb = json.loads(hb_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"ERROR: failed to parse {hb_path}: {exc}", file=sys.stderr)
        return 2

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    can_write_github = bool(not args.dry_run and token and repo)
    can_bump_signal = bool(can_write_github and not args.issues_only)

    # 1. Dead Man's Switch: check script_heartbeat_utc
    script_dt = parse_iso_dt(hb.get("script_heartbeat_utc"))
    if script_dt is None:
        print(f"WARN_INVALID_SCRIPT_HEARTBEAT checked_at={checked_iso}")
    else:
        script_lag = (now_dt - script_dt).total_seconds() / 60.0
        if script_lag > args.script_threshold_minutes:
            print(f"ALERT_DEADMAN script_lag_min={script_lag:.1f} threshold={args.script_threshold_minutes}")
            if can_write_github:
                body = (
                    "外部死人開關偵測到主帳號「白板自動按鈴小幫手」超過容許時間未打卡。\n\n"
                    f"- 最後打卡時間：`{script_dt.astimezone(TW_TZ).isoformat(timespec='seconds')}`\n"
                    f"- 已失聯時間：約 `{script_lag:.1f}` 分鐘（上限 `{args.script_threshold_minutes}` 分鐘）\n"
                    f"- 最近檢查時間：`{checked_iso}`\n\n"
                    "請檢查 Google Apps Script 觸發器、執行紀錄或授權狀態；恢復打卡後本告警將自動關閉。"
                )
                upsert_issue(token, repo, DEADMAN_ISSUE_TITLE, body)
        else:
            print(f"OK_SCRIPT_HEARTBEAT script_lag_min={script_lag:.1f}")
            if can_write_github:
                close_issue_if_open(
                    token,
                    repo,
                    DEADMAN_ISSUE_TITLE,
                    f"已恢復：主帳號巡邏小幫手已於 `{script_dt.astimezone(TW_TZ).isoformat(timespec='seconds')}` 正常打卡，於 `{checked_iso}` 自動關閉告警。",
                )

    # 2. Board Stall Guard
    boards = hb.get("boards", [])
    if not isinstance(boards, list):
        boards = []

    recent_commits = get_recent_signal_commits(repo_dir, limit=30)
    last_signal_dt = recent_commits[0][1] if recent_commits else None

    escalated_lines: list[str] = []
    reping_sent_this_run = False

    for entry in boards:
        if not isinstance(entry, dict):
            continue
        doc = str(entry.get("doc", "")).strip()
        waiting_for = str(entry.get("waiting_for", "none")).strip()
        top_speaker = str(entry.get("top_speaker", "unknown")).strip()
        edit_raw = str(entry.get("last_doc_edit_utc", "")).strip()
        edit_dt = parse_iso_dt(edit_raw)

        if not doc or edit_dt is None:
            continue
        if not waiting_for or waiting_for.lower() in {"none", "yp"}:
            continue

        lag_min = (now_dt - edit_dt).total_seconds() / 60.0
        if lag_min <= args.board_threshold_minutes:
            print(f"OK_BOARD doc={doc} waiting_for={waiting_for} lag_min={lag_min:.1f}")
            continue

        reping_marker = f"watchdog: re-ping {doc} for {edit_raw}"
        escalate_marker = f"watchdog: escalate {doc} for {edit_raw}"

        reping_commit = next((c for c in recent_commits if reping_marker in c[2]), None)
        escalate_commit = next((c for c in recent_commits if escalate_marker in c[2]), None)

        if reping_commit is None:
            # Phase 1: Auto re-ping once (enforce >= 65s gap from last signal commit)
            gap_sec = (now_dt - last_signal_dt).total_seconds() if last_signal_dt else 9999.0
            if reping_sent_this_run or gap_sec < MIN_REPING_GAP_SECONDS:
                print(
                    f"DEFER_REPING doc={doc} waiting_for={waiting_for} lag_min={lag_min:.1f} "
                    f"gap_sec={gap_sec:.1f} (<{MIN_REPING_GAP_SECONDS}s)"
                )
                continue

            print(f"AUTO_REPING doc={doc} waiting_for={waiting_for} lag_min={lag_min:.1f}")
            if can_bump_signal:
                bump_signal_via_api(token, repo, doc, waiting_for, reping_marker, now_dt)
                reping_sent_this_run = True
                last_signal_dt = now_dt
        else:
            # Phase 2: Already re-pinged; check if still stalled after escalate threshold
            since_reping_min = (now_dt - reping_commit[1]).total_seconds() / 60.0
            if since_reping_min >= args.escalate_after_reping_minutes:
                print(
                    f"ESCALATE_BOARD doc={doc} waiting_for={waiting_for} lag_min={lag_min:.1f} "
                    f"since_reping_min={since_reping_min:.1f}"
                )
                escalated_lines.append(
                    f"- 白板 `{doc}`：最新發言 `{top_speaker}`、待接球 `{waiting_for}`、"
                    f"已停滯約 `{lag_min:.1f}` 分鐘（補按門鈴後仍逾 `{since_reping_min:.1f}` 分鐘無動靜）"
                )
                if escalate_commit is None and can_bump_signal:
                    gap_sec = (now_dt - last_signal_dt).total_seconds() if last_signal_dt else 9999.0
                    if not reping_sent_this_run and gap_sec >= MIN_REPING_GAP_SECONDS:
                        bump_signal_via_api(token, repo, doc, "Muse", escalate_marker, now_dt)
                        reping_sent_this_run = True
                        last_signal_dt = now_dt
            else:
                print(
                    f"WAITING_AFTER_REPING doc={doc} waiting_for={waiting_for} "
                    f"since_reping_min={since_reping_min:.1f}/{args.escalate_after_reping_minutes}"
                )

    if escalated_lines:
        if can_write_github:
            body = (
                "以下協作白板在自動補按門鈴一次後，仍超過 15 分鐘無動靜，請槿汐或 YP 介入確認：\n\n"
                + "\n".join(escalated_lines)
                + f"\n\n- 最近檢查時間：`{checked_iso}`\n"
                "待白板恢復更新後，本告警將自動關閉。"
            )
            upsert_issue(token, repo, STALL_ISSUE_TITLE, body)
    else:
        if can_write_github:
            close_issue_if_open(
                token,
                repo,
                STALL_ISSUE_TITLE,
                f"已恢復：所有待接球白板皆於容許時間內有動靜，於 `{checked_iso}` 自動關閉告警。",
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
