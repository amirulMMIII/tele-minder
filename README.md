# Tele-minder automation

Tele-minder runs one of four explicit task scopes. Scheduled runs execute the Gmail reminder at 07:00 UTC and daily routine at 08:00 UTC, the weekly report audit on Monday at 09:00 UTC, and annual checks at 10:00 UTC on January 1. Use the GitHub Actions **Run workflow** control to run any scope manually. GitHub scheduled workflows are best-effort and are not guaranteed to start at the exact minute.

## Scopes

- `daily`: summarizes the configured routine tasks from `DAILY_TASKS` (a JSON array of strings).
- `weekly_audit`: audits the trailing seven calendar days (including the run date), reporting missing dates and entries whose `anomaly` field is set. `WEEKLY_REPORTS` is a JSON array of objects such as `[{"date":"2026-12-07","anomaly":false}]`.
- `gmail_reminder`: sends pending entries from `GMAIL_REMINDERS`, a JSON array of objects with required `id` and `title`, and optional ISO `due_date` and boolean `pending` fields. Messages go to `GMAIL_TO`, defaulting to `amirulmmiii@gmail.com`. Configure both `GMAIL_USER` and `GMAIL_APP_PASSWORD` as GitHub Actions secrets to enable Gmail SMTP. If both are absent, live sending is skipped without consuming idempotency keys.
- `yearly`: summarizes annual milestones from `YEARLY_TASKS` (a JSON array of strings).

For scheduled GitHub Actions runs, set repository Actions Variables `DAILY_TASKS`, `WEEKLY_REPORTS`, and `YEARLY_TASKS` to the JSON values used by those scopes. Set `GMAIL_REMINDERS`, `GMAIL_USER`, and `GMAIL_APP_PASSWORD` as repository Actions Secrets. The workflow passes these values to the selected scope; unset data variables behave as empty lists.

Legacy Telegram delivery remains available for daily, weekly, and yearly summaries when both `TELEGRAM_TOKEN` and `CHAT_ID` are set. Without notification credentials, summaries are printed to standard output.

## Idempotency and local checks

Daily, weekly, and yearly runs use deterministic date/week/year keys; Gmail reminders use a deterministic run-date and reminder-ID key. The key is claimed before an external send, preferring at-most-once delivery over a possible duplicate when a network response is ambiguous. If a send fails after claiming, inspect delivery before manually clearing that key. State is stored outside the repository: in GitHub Actions it is restored/saved through Actions cache under `runner.temp`; locally it defaults to the operating-system temporary directory. Workflow concurrency prevents overlapping runs, while cached state suppresses repeated scope/reminder sends. Do not delete that state if duplicate suppression is required.

Run locally with `python reminder.py --scope daily` (or `weekly_audit`, `gmail_reminder`, `yearly`). `--as-of YYYY-MM-DD` makes date-based checks repeatable. `--dry-run` simulates notification delivery while recording idempotency state, so running the same command twice shows the second invocation as `duplicate_suppressed` without sending a message.

Inputs are validated before processing. Errors are written to standard error and return a non-zero exit code. The workflow does not require new repository state files; runtime state is kept outside the checkout.
