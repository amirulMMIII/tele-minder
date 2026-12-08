"""Tele-minder task router with deterministic, externally stored idempotency keys."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import smtplib
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

load_dotenv()

SCOPES = ("daily", "weekly_audit", "gmail_reminder", "yearly")
DEFAULT_GMAIL_TO = "amirulmmiii@gmail.com"
TELEGRAM_API = "https://api.telegram.org/bot"


class ConfigurationError(ValueError):
    """Raised when user-provided configuration is invalid."""


def _json_env(name: str, default: Any) -> Any:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"{name} must contain valid JSON: {exc.msg}") from exc


def _task_list(name: str) -> list[str]:
    value = _json_env(name, [])
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ConfigurationError(f"{name} must be a JSON array of non-empty strings")
    return [item.strip() for item in value]


def _weekly_reports() -> list[dict[str, Any]]:
    reports = _json_env("WEEKLY_REPORTS", [])
    if not isinstance(reports, list):
        raise ConfigurationError("WEEKLY_REPORTS must be a JSON array")
    for report in reports:
        if not isinstance(report, dict) or not isinstance(report.get("date"), str):
            raise ConfigurationError("Each WEEKLY_REPORTS item must be an object with an ISO date field")
        try:
            date.fromisoformat(report["date"])
        except ValueError as exc:
            raise ConfigurationError(f"Invalid weekly report date: {report['date']}") from exc
        if "anomaly" in report and not isinstance(report["anomaly"], (bool, str, list)):
            raise ConfigurationError("A report anomaly must be a boolean, string, or array")
    return reports


def _gmail_reminders() -> list[dict[str, Any]]:
    reminders = _json_env("GMAIL_REMINDERS", [])
    if not isinstance(reminders, list):
        raise ConfigurationError("GMAIL_REMINDERS must be a JSON array")
    seen_ids: set[str] = set()
    for item in reminders:
        if not isinstance(item, dict):
            raise ConfigurationError("Each Gmail reminder must be a JSON object")
        reminder_id, title = item.get("id"), item.get("title")
        if not isinstance(reminder_id, str) or not reminder_id.strip() or not isinstance(title, str) or not title.strip():
            raise ConfigurationError("Each Gmail reminder requires non-empty string fields: id and title")
        if reminder_id in seen_ids:
            raise ConfigurationError(f"Duplicate Gmail reminder id in input: {reminder_id}")
        seen_ids.add(reminder_id)
        due_date = item.get("due_date")
        if due_date is not None:
            if not isinstance(due_date, str):
                raise ConfigurationError("Gmail reminder due_date must be an ISO date string")
            try:
                date.fromisoformat(due_date)
            except ValueError as exc:
                raise ConfigurationError(f"Invalid Gmail reminder due_date: {due_date}") from exc
        if "pending" in item and not isinstance(item["pending"], bool):
            raise ConfigurationError("Gmail reminder pending must be a boolean")
    return reminders


def period_key(scope: str, as_of: date) -> str:
    if scope == "daily":
        return f"daily:{as_of.isoformat()}"
    if scope == "weekly_audit":
        iso = as_of.isocalendar()
        return f"weekly_audit:{iso.year}-W{iso.week:02d}"
    if scope == "yearly":
        return f"yearly:{as_of.year}"
    raise ConfigurationError(f"Scope has no period key: {scope}")


def _state_path() -> Path:
    configured = os.getenv("TELEMINDER_STATE_DIR")
    root = Path(configured) if configured else Path(tempfile.gettempdir()) / "tele-minder-state"
    return root / "idempotency.json"


def _load_state() -> set[str]:
    path = _state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return set()
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read idempotency state at {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("completed"), list) or any(not isinstance(k, str) for k in data["completed"]):
        raise RuntimeError(f"Invalid idempotency state format at {path}")
    return set(data["completed"])


def _save_state(keys: set[str]) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"completed": sorted(keys)}, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise RuntimeError(f"Cannot persist idempotency state at {path}: {exc}") from exc


def _telegram_send(text: str) -> bool:
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    chat_id = os.getenv("CHAT_ID", "").strip()
    if not token or not chat_id:
        print("notification=stdout_only (Telegram credentials not configured)")
        return False
    response = requests.post(
        f"{TELEGRAM_API}{token}/sendMessage",
        data={"chat_id": chat_id, "text": text},
        timeout=15,
    )
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict) or body.get("ok") is not True:
        raise RuntimeError("Telegram API did not confirm message delivery")
    return True


def _gmail_credentials() -> tuple[str, str] | None:
    user = os.getenv("GMAIL_USER", "").strip()
    password = os.getenv("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if not user and not password:
        return None
    if not user or not password:
        raise ConfigurationError("Set both GMAIL_USER and GMAIL_APP_PASSWORD, or leave both unset")
    if "@" not in user:
        raise ConfigurationError("GMAIL_USER must be an email address")
    return user, password


def _send_gmail(user: str, password: str, recipient: str, reminder: dict[str, Any], key: str) -> None:
    message = EmailMessage()
    message["From"] = user
    message["To"] = recipient
    message["Subject"] = f"Reminder: {reminder['title']}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    message["Message-ID"] = f"<teleminder-{digest}@{user.split('@', 1)[1]}>"
    due = reminder.get("due_date")
    message.set_content(f"Reminder: {reminder['title']}\n" + (f"Due date: {due}\n" if due else ""))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
        server.login(user, password)
        server.send_message(message)


def _daily_summary(as_of: date) -> str:
    tasks = _task_list("DAILY_TASKS")
    return f"Daily routine summary ({as_of.isoformat()}): {len(tasks)} task(s) configured." + (" Tasks: " + "; ".join(tasks) if tasks else " No daily tasks configured.")


def _weekly_summary(as_of: date) -> str:
    reports = _weekly_reports()
    start = as_of - timedelta(days=6)
    expected = {start + timedelta(days=offset) for offset in range(7)}
    present: set[date] = set()
    anomalies: list[str] = []
    for item in reports:
        report_date = date.fromisoformat(item["date"])
        if start <= report_date <= as_of:
            present.add(report_date)
            anomaly = item.get("anomaly", False)
            if anomaly is True or (isinstance(anomaly, str) and anomaly.strip()) or (isinstance(anomaly, list) and anomaly):
                anomalies.append(f"{report_date.isoformat()}: {anomaly}")
    missing = sorted(expected - present)
    return (
        f"Weekly report audit ({start.isoformat()} through {as_of.isoformat()}): "
        f"{len(present)}/7 report day(s) found; {len(missing)} missing; {len(anomalies)} anomaly/anomalies."
        + (" Missing: " + ", ".join(day.isoformat() for day in missing) + "." if missing else "")
        + (" Anomalies: " + "; ".join(anomalies) + "." if anomalies else "")
    )


def _yearly_summary(as_of: date) -> str:
    tasks = _task_list("YEARLY_TASKS")
    return f"Yearly checks ({as_of.year}): {len(tasks)} milestone(s) configured." + (" Milestones: " + "; ".join(tasks) if tasks else " No yearly milestones configured.")


def run_scope(scope: str, as_of: date, dry_run: bool = False) -> int:
    if scope not in SCOPES:
        raise ConfigurationError(f"Unknown scope {scope!r}; choose one of: {', '.join(SCOPES)}")
    state = _load_state()
    if scope == "gmail_reminder":
        reminders = [item for item in _gmail_reminders() if item.get("pending", True)]
        credentials = _gmail_credentials() if not dry_run else None
        recipient = os.getenv("GMAIL_TO", DEFAULT_GMAIL_TO).strip()
        if "@" not in recipient:
            raise ConfigurationError("GMAIL_TO must be an email address")
        if not reminders:
            print(f"scope={scope} result=no_pending_reminders")
            return 0
        if not dry_run and credentials is None:
            print(f"scope={scope} result=skipped credentials_missing reminders={len(reminders)}")
            return 0
        processed = 0
        for reminder in reminders:
            key = f"gmail_reminder:{as_of.isoformat()}:{reminder['id']}"
            if key in state:
                print(f"scope={scope} reminder_id={reminder['id']} result=duplicate_suppressed")
                continue
            state.add(key)
            _save_state(state)
            if dry_run:
                print(f"scope={scope} reminder_id={reminder['id']} result=dry_run recipient={recipient}")
            else:
                assert credentials is not None
                _send_gmail(credentials[0], credentials[1], recipient, reminder, key)
                print(f"scope={scope} reminder_id={reminder['id']} result=sent")
            processed += 1
        print(f"scope={scope} result=complete processed={processed}")
        return 0

    key = period_key(scope, as_of)
    if key in state:
        print(f"scope={scope} result=duplicate_suppressed key={key}")
        return 0
    if scope == "daily":
        summary = _daily_summary(as_of)
    elif scope == "weekly_audit":
        summary = _weekly_summary(as_of)
    else:
        summary = _yearly_summary(as_of)
    print(summary)
    # Claim before side effects: prefer at-most-once delivery if a network
    # response is ambiguous, rather than risking a duplicate on rerun.
    state.add(key)
    _save_state(state)
    if dry_run:
        print("notification=dry_run")
    elif os.getenv("TELEGRAM_TOKEN") and os.getenv("CHAT_ID"):
        _telegram_send(summary)
    else:
        print("notification=stdout_only (Telegram credentials not configured)")
    print(f"scope={scope} result=complete key={key}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one idempotent tele-minder task scope.")
    parser.add_argument("--scope", choices=SCOPES, default="daily")
    parser.add_argument("--as-of", help="Override UTC date for repeatable checks (YYYY-MM-DD).")
    parser.add_argument("--dry-run", action="store_true", help="Simulate delivery and persist keys for idempotency testing.")
    args = parser.parse_args(argv)
    try:
        run_date = date.fromisoformat(args.as_of) if args.as_of else datetime.now(timezone.utc).date()
        return run_scope(args.scope, run_date, args.dry_run)
    except (ValueError, RuntimeError, requests.RequestException, smtplib.SMTPException, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
