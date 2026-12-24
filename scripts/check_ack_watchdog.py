#!/usr/bin/env python3
"""Zero-token GitHub Actions watchdog for signal-ping ack tracking.

Checks recent `signal.json` commits (path-filtered) to find the latest signal
targeting Muse/ALL and not authored by Muse (including aliases), compares it
against `ack.json`, and manages a single deduplicated GitHub Issue on lag.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TW_TZ = timezone(timedelta(hours=8))
ISSUE_TITLE = "[signal-ping] Muse 門鈴疑似漏接告警"
MUSE_ALIASES = {"muse", "助理", "槿汐"}
ALL_ALIASES = {"all", "everyone", "全員", "全部", "大家"}
SPLIT_RE = re.compile(r"[,，、;/|\s]+")


def normalize_token(value: str) -> str:
    return value.strip().lower()


def is_from_muse(sender: Any) -> bool:
    if not isinstance(sender, str):
        return False
    return normalize_token(sender) in MUSE_ALIASES


def is_to_muse_or_all(to_field: Any) -> bool:
    tokens: list[str] = []
    if isinstance(to_field, str):
        tokens.extend(t for t in SPLIT_RE.split(to_field) if t)
    elif isinstance(to_field, list):
        for item in to_field:
            if isinstance(item, str):
                tokens.extend(t for t in SPLIT_RE.split(item) if t)
    for tok in tokens:
        norm = normalize_token(tok)
        if norm in MUSE_ALIASES or norm in ALL_ALIASES:
            return True
    return False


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
        dt = dt.replace(tzinfo=TW_TZ)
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


def find_latest_target_signal(repo_dir: Path, limit: int = 50) -> dict[str, Any] | None:
    """Scan git history strictly for commits touching `signal.json`."""
    log_out = run_git(
        repo_dir,
        "log",
        f"-n{limit}",
        "--format=%H%x1f%cI",
        "--",
        "signal.json",
    )
    for line in log_out.splitlines():
        line = line.strip()
        if not line or "\x1f" not in line:
            continue
        sha, commit_iso = line.split("\x1f", 1)
        try:
            raw_json = run_git(repo_dir, "show", f"{sha}:signal.json")
            data = json.loads(raw_json)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        try:
            seq = int(data.get("seq"))
        except (TypeError, ValueError):
            continue
        sender = str(data.get("from", "")).strip()
        to_field = data.get("to", "")
        if is_from_muse(sender):
            continue
        if not is_to_muse_or_all(to_field):
            continue

        # Prefer signal's own timestamp (`updated_at` or `ts`); fall back to
        # the commit timestamp of THIS signal.json commit (never HEAD).
        sig_dt = parse_iso_dt(data.get("updated_at")) or parse_iso_dt(data.get("ts"))
        ts_source = "signal.json"
        if sig_dt is None:
            sig_dt = parse_iso_dt(commit_iso)
            ts_source = "signal_commit"
        if sig_dt is None:
            continue

        return {
            "seq": seq,
            "from": sender,
            "to": to_field,
            "doc": str(data.get("doc", "")).strip(),
            "signal_dt": sig_dt,
            "signal_iso": sig_dt.astimezone(TW_TZ).isoformat(timespec="seconds"),
            "ts_source": ts_source,
            "commit_sha": sha[:10],
        }
    return None


def load_ack(ack_path: Path, override_seq: int | None = None) -> tuple[int, str]:
    if override_seq is not None:
        return override_seq, "(test_override)"
    if not ack_path.is_file():
        return 0, "(missing)"
    try:
        data = json.loads(ack_path.read_text(encoding="utf-8"))
        ack_seq = int(data.get("ack_seq", 0))
        ack_at = str(data.get("ack_at", "")).strip() or "(unknown)"
        return ack_seq, ack_at
    except Exception as exc:
        print(f"WARNING: failed to parse {ack_path}: {exc}", file=sys.stderr)
        return 0, "(parse_error)"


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
            "User-Agent": "signal-ping-ack-watchdog",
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


def find_open_alert_issue(token: str, repo: str) -> dict[str, Any] | None:
    params = urllib.parse.urlencode({"state": "open", "per_page": "50"})
    url = f"https://api.github.com/repos/{repo}/issues?{params}"
    items = github_api(token, "GET", url)
    if not isinstance(items, list):
        raise RuntimeError("Unexpected GitHub issues list response")
    for item in items:
        if "pull_request" in item:
            continue
        if item.get("title") == ISSUE_TITLE:
            return item
    return None


def upsert_alert_issue(
    token: str,
    repo: str,
    signal: dict[str, Any],
    ack_seq: int,
    ack_at: str,
    lag_minutes: float,
    checked_iso: str,
) -> int:
    body = (
        "自動備援巡檢偵測到 Muse（助理）已讀序號落後且超過容許時間。\n\n"
        f"- 最新待接序號：`seq={signal['seq']}`（doc=`{signal['doc'] or 'unknown'}`）\n"
        f"- 訊號時間：`{signal['signal_iso']}`（來源：`{signal['ts_source']}`）\n"
        f"- 目前已讀序號：`ack_seq={ack_seq}`（`ack_at={ack_at}`）\n"
        f"- 延遲時間：約 `{lag_minutes:.1f}` 分鐘\n"
        f"- 最近檢查時間：`{checked_iso}`\n\n"
        "待 `ack.json` 追上最新序號後，排程將自動關閉本告警。"
    )
    existing = find_open_alert_issue(token, repo)
    if existing:
        number = int(existing["number"])
        url = f"https://api.github.com/repos/{repo}/issues/{number}"
        github_api(token, "PATCH", url, {"body": body})
        print(f"ISSUE_UPDATED number={number} target_seq={signal['seq']} ack_seq={ack_seq}")
        return number

    url = f"https://api.github.com/repos/{repo}/issues"
    created = github_api(token, "POST", url, {"title": ISSUE_TITLE, "body": body})
    number = int(created["number"])
    print(f"ISSUE_CREATED number={number} target_seq={signal['seq']} ack_seq={ack_seq}")
    return number


def close_alert_issue_if_open(
    token: str,
    repo: str,
    ack_seq: int,
    ack_at: str,
    target_seq: int | None,
    checked_iso: str,
) -> int | None:
    existing = find_open_alert_issue(token, repo)
    if not existing:
        return None
    number = int(existing["number"])
    comment_url = f"https://api.github.com/repos/{repo}/issues/{number}/comments"
    comment_body = (
        f"已恢復：`ack_seq={ack_seq}`（`ack_at={ack_at}`）已追上"
        + (f" `seq={target_seq}`" if target_seq is not None else "")
        + f"，於 `{checked_iso}` 自動關閉告警。"
    )
    github_api(token, "POST", comment_url, {"body": comment_body})
    issue_url = f"https://api.github.com/repos/{repo}/issues/{number}"
    github_api(token, "PATCH", issue_url, {"state": "closed"})
    print(f"ISSUE_CLOSED number={number} ack_seq={ack_seq}")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-token signal-ping ack watchdog")
    parser.add_argument("--repo-dir", type=Path, default=Path("."), help="Path to git repo")
    parser.add_argument("--ack-file", type=Path, default=None, help="Path to ack.json")
    parser.add_argument(
        "--threshold-minutes",
        type=float,
        default=float(os.environ.get("THRESHOLD_MINUTES", "10") or "10"),
        help="Lag threshold in minutes before alerting",
    )
    parser.add_argument("--history-limit", type=int, default=50, help="Max signal.json commits to scan")
    parser.add_argument("--now", default="", help="Override current ISO timestamp (for testing)")
    parser.add_argument("--override-ack-seq", default="", help="Override ack_seq (for testing)")
    parser.add_argument("--dry-run", action="store_true", help="Do not call GitHub Issues API")
    args = parser.parse_args()

    repo_dir = args.repo_dir.resolve()
    ack_path = args.ack_file.resolve() if args.ack_file else (repo_dir / "ack.json")

    now_dt = parse_iso_dt(args.now) if args.now else datetime.now(TW_TZ)
    if now_dt is None:
        print(f"ERROR: invalid --now timestamp: {args.now}", file=sys.stderr)
        return 2
    checked_iso = now_dt.astimezone(TW_TZ).isoformat(timespec="seconds")

    override_raw = args.override_ack_seq or os.environ.get("TEST_OVERRIDE_ACK_SEQ", "").strip()
    override_seq: int | None = None
    if override_raw:
        try:
            override_seq = int(override_raw)
        except ValueError:
            print(f"ERROR: invalid override ack_seq: {override_raw}", file=sys.stderr)
            return 2

    signal = find_latest_target_signal(repo_dir, limit=args.history_limit)
    ack_seq, ack_at = load_ack(ack_path, override_seq=override_seq)

    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()

    if signal is None:
        print(f"OK_NO_TARGET_SIGNAL ack_seq={ack_seq} checked_at={checked_iso}")
        if not args.dry_run and token and repo:
            close_alert_issue_if_open(token, repo, ack_seq, ack_at, None, checked_iso)
        return 0

    target_seq = int(signal["seq"])
    lag_minutes = (now_dt - signal["signal_dt"]).total_seconds() / 60.0

    if ack_seq >= target_seq:
        print(
            f"OK_CAUGHT_UP target_seq={target_seq} ack_seq={ack_seq} "
            f"doc={signal['doc']} checked_at={checked_iso}"
        )
        if not args.dry_run:
            if not token or not repo:
                print("ERROR: GITHUB_TOKEN and GITHUB_REPOSITORY are required outside --dry-run", file=sys.stderr)
                return 2
            close_alert_issue_if_open(token, repo, ack_seq, ack_at, target_seq, checked_iso)
        return 0

    if lag_minutes <= args.threshold_minutes:
        print(
            f"PENDING_WITHIN_WINDOW target_seq={target_seq} ack_seq={ack_seq} "
            f"lag_min={lag_minutes:.1f} threshold_min={args.threshold_minutes} "
            f"doc={signal['doc']} checked_at={checked_iso}"
        )
        return 0

    print(
        f"ALERT_LAG target_seq={target_seq} ack_seq={ack_seq} "
        f"lag_min={lag_minutes:.1f} threshold_min={args.threshold_minutes} "
        f"signal_at={signal['signal_iso']} doc={signal['doc']} checked_at={checked_iso}"
    )
    if args.dry_run:
        return 1

    if not token or not repo:
        print("ERROR: GITHUB_TOKEN and GITHUB_REPOSITORY are required outside --dry-run", file=sys.stderr)
        return 2

    upsert_alert_issue(token, repo, signal, ack_seq, ack_at, lag_minutes, checked_iso)
    return 1


def run_heartbeat_watchdog() -> int:
    hb_script = Path(__file__).with_name("check_board_heartbeat.py")
    if not hb_script.is_file():
        return 0
    cmd = [sys.executable, str(hb_script), "--issues-only"]
    if "--dry-run" in sys.argv[1:]:
        cmd.append("--dry-run")
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


if __name__ == "__main__":
    try:
        ack_rc = main()
        hb_rc = run_heartbeat_watchdog()
        sys.exit(ack_rc if ack_rc != 0 else hb_rc)
    except Exception as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(2)
