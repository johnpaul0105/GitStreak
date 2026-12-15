"""Optional e-mail notifications (standard library only).

Flow in GitHub Actions:

1. ``python -m src.main`` writes a small hand-off file (``GITSTREAK_NOTIFICATION_FILE``,
   under ``$RUNNER_TEMP``, never uploaded) describing the structured outcome and,
   only when a target update was *verified*, the facts of that update.
2. A separate step, the only one that receives the e-mail secrets, runs
   ``python -m src.email_notifier --payload <file>`` and decides whether to send.

Guarantees and limits:

* Success mail is sent only for a verified update, by the one run that recorded
  it (single-repo: the run that pushed and verified the daily record; multi-repo:
  the run whose controller "completed" commit landed). Reruns find the day
  already completed and produce no success payload, so no duplicate mail. No
  extra commits are made to track notifications.
* Each message is submitted at most once. A failure after the message was
  handed to the server is reported as ``uncertain`` and never resent. SMTP
  cannot guarantee exactly-once delivery, and acceptance by the SMTP server
  does not prove the message reached an inbox.
* Notification problems never change the GitStreak outcome or undo commits.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import smtplib
import socket
import ssl
import sys
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from .config import Config, ConfigError, EmailConfig, load_config, read_dotenv
from .logger import actions_annotation, get_logger, redact, register_secret, setup_logging
from .time_utils import parse_github_timestamp, to_local

SUCCESS_KINDS = ("success", "recovered")
FAILURE_KINDS = ("failure", "bookkeeping_warning")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+$")
MAX_RECIPIENTS = 10
ATTRIBUTION = (
    "Sent automatically by GitStreak (bot). Maintenance commits are authored by github-actions[bot] "
    "and are not manual developer activity. Acceptance by the mail server does not guarantee inbox delivery."
)


# --------------------------------------------------------------------------
# Hand-off payload (written by src.main)
# --------------------------------------------------------------------------


def safe_link(url: Optional[str], server_url: str = "https://github.com") -> Optional[str]:
    """Return ``url`` only if it is an https link to the GitHub server host."""
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        server = urllib.parse.urlsplit(server_url)
    except ValueError:
        return None
    if parts.scheme != "https" or server.scheme != "https" or not parts.hostname:
        return None
    if parts.netloc.lower() != server.netloc.lower() or "@" in parts.netloc:
        return None
    if not re.match(r"^/[A-Za-z0-9_.\-/]*$", parts.path) or parts.query or parts.fragment:
        return None
    return url


def run_url(env: Mapping[str, str]) -> Optional[str]:
    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    repo, run_id = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    if not _REPO_RE.match(repo) or not run_id.isdigit():
        return None
    return safe_link(f"{server}/{repo}/actions/runs/{run_id}", server)


def build_payload(result: Mapping[str, Any], facts: Optional[Mapping[str, Any]], cfg: EmailConfig,
                  env: Mapping[str, str]) -> Dict[str, Any]:
    """Decide the notification kind from the structured result and redact
    private details unless ``include_private_details`` is enabled."""
    outcome = result.get("outcome")
    kind: Optional[str] = None
    if not result.get("dry_run"):
        if facts:
            kind = str(facts.get("kind"))
            if kind in SUCCESS_KINDS and outcome != "SUCCESS":
                kind = None  # never claim success the engine did not report
        elif outcome in ("FAILED", "UNCERTAIN", "INCONCLUSIVE"):
            kind = "failure"

    server = env.get("GITHUB_SERVER_URL") or "https://github.com"
    shown: Optional[Dict[str, Any]] = None
    if facts and kind:
        shown = {k: facts.get(k) for k in ("mode", "repository", "branch", "path", "commit_sha", "operation_id",
                                           "selection", "personal_push_count", "verified_at_utc")}
        redacted = bool(facts.get("private")) and not cfg.include_private_details
        if redacted:
            shown.update(repository=facts.get("alias") or "<private repository>", branch="<redacted>", commit_sha=None)
        sha = str(shown.get("commit_sha") or "")
        repo = str(shown.get("repository") or "")
        shown["commit_sha"] = sha if _SHA_RE.match(sha) else None
        shown["commit_url"] = (safe_link(f"{server}/{repo}/commit/{sha}", server)
                               if shown["commit_sha"] and _REPO_RE.match(repo) else None)
        shown["redacted"] = redacted
    return {
        "schema_version": 1,
        "kind": kind,
        "outcome": outcome,
        "message": result.get("message"),
        "dry_run": bool(result.get("dry_run")),
        "target_date": result.get("target_date"),
        "execution_id": result.get("execution_id"),
        "facts": shown,
        "run_url": run_url(env),
    }


def write_payload(path: Path, result: Mapping[str, Any], facts: Optional[Mapping[str, Any]], config: Config,
                  env: Mapping[str, str]) -> None:
    payload = build_payload(result, facts, config.email_notifications, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# --------------------------------------------------------------------------
# Credentials
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Credentials:
    sender: str
    recipients: Tuple[str, ...]
    password: str


ENV_NAMES = ("GITSTREAK_EMAIL_FROM", "GITSTREAK_EMAIL_TO", "GITSTREAK_EMAIL_APP_PASSWORD")


def load_credentials(env: Mapping[str, str], smtp_host: str) -> Tuple[Optional[Credentials], Optional[str]]:
    values = {n: (env.get(n) or "").strip() for n in ENV_NAMES}
    for v in values.values():
        register_secret(v)
    missing = [n for n, v in values.items() if not v]
    if missing:
        return None, "missing secret(s): " + ", ".join(missing)
    sender = values["GITSTREAK_EMAIL_FROM"]
    recipients = tuple(r.strip() for r in re.split(r"[,;]", values["GITSTREAK_EMAIL_TO"]) if r.strip())
    for r in recipients:
        register_secret(r)
    if not _EMAIL_RE.match(sender):
        return None, "GITSTREAK_EMAIL_FROM is not a single valid e-mail address"
    if not recipients or len(recipients) > MAX_RECIPIENTS or not all(_EMAIL_RE.match(r) for r in recipients):
        return None, f"GITSTREAK_EMAIL_TO must be 1-{MAX_RECIPIENTS} valid addresses separated by commas"
    password = values["GITSTREAK_EMAIL_APP_PASSWORD"].replace(" ", "")
    register_secret(password)
    if smtp_host == "smtp.gmail.com" and not re.fullmatch(r"[a-z]{16}", password.lower()):
        return None, ("GITSTREAK_EMAIL_APP_PASSWORD must be a 16-letter Google app password; "
                      "normal Gmail passwords are refused")
    return Credentials(sender, recipients, password), None


# --------------------------------------------------------------------------
# Message
# --------------------------------------------------------------------------


def _local_time(iso: Optional[str], tz_name: str, config: Optional[Config]) -> str:
    dt = parse_github_timestamp(iso) if iso else datetime.now(timezone.utc)
    if config is None:
        return dt.isoformat(timespec="seconds")
    local = to_local(dt, config.tz)
    offset = local.strftime("%z")
    return f"{local:%Y-%m-%d %H:%M:%S} {tz_name} (UTC{offset[:3]}:{offset[3:]})"


def _rows(payload: Mapping[str, Any], config: Optional[Config]) -> Tuple[str, str, List[Tuple[str, str, Optional[str]]]]:
    kind = payload.get("kind")
    tz_name = config.timezone if config else "UTC"
    date_ = payload.get("target_date") or "-"
    facts = payload.get("facts") or {}
    rows: List[Tuple[str, str, Optional[str]]] = []
    if kind == "test":
        subject = "[GitStreak TEST] Test e-mail - no changes were made"
        lead = ("This is a TEST message from GitStreak. No activity was checked and no commits or pushes "
                "were made. If you can read this, e-mail notifications are configured correctly.")
        rows.append((f"Sent at ({tz_name})", _local_time(None, tz_name, config), None))
    elif kind in SUCCESS_KINDS or kind == "bookkeeping_warning":
        if kind == "success":
            subject = f"[GitStreak] Maintenance update verified - {date_}"
            lead = "GitStreak made its daily bot-authored maintenance update and verified it on the intended branch."
        elif kind == "recovered":
            subject = f"[GitStreak] Maintenance update recorded (recovered) - {date_}"
            lead = ("An earlier run's maintenance update was found on the target and verified, and has now been "
                    "recorded. No second write was made.")
        else:
            subject = f"[GitStreak] Warning: update verified, bookkeeping incomplete - {date_}"
            lead = ("The maintenance update landed on the target and was verified, but GitStreak could not record "
                    "completion in its controller repository. This is not a full success. The next run will "
                    "record it without writing again.")
        rows += [
            (f"Verified at ({tz_name})", _local_time(facts.get("verified_at_utc"), tz_name, config), None),
            ("Repository", str(facts.get("repository") or "-"), None),
            ("Branch", str(facts.get("branch") or "-"), None),
            ("Updated file", str(facts.get("path") or "-"), None),
            ("Personal pushes detected",
             "-" if facts.get("personal_push_count") is None else str(facts.get("personal_push_count")), None),
        ]
        if facts.get("selection"):
            rows.append(("Selection strategy", str(facts["selection"]), None))
        rows.append(("Commit", str(facts.get("commit_sha") or "not available"), facts.get("commit_url")))
        rows.append(("Operation ID", str(facts.get("operation_id") or "-"), None))
        if facts.get("redacted"):
            rows.append(("Privacy", "Private repository details redacted (include_private_details is off)", None))
    else:
        subject = f"[GitStreak] Run {payload.get('outcome')} - {date_}"
        lead = "GitStreak did not complete a maintenance update. Nothing was claimed as success."
        rows += [("Outcome", str(payload.get("outcome")), None), ("Details", str(payload.get("message") or "-"), None),
                 ("Target date", str(date_), None), ("Execution ID", str(payload.get("execution_id") or "-"), None)]
    rows.append(("Workflow run", payload.get("run_url") or "not available", payload.get("run_url")))
    return subject, lead, rows


def build_message(payload: Mapping[str, Any], creds: Credentials, config: Optional[Config]) -> EmailMessage:
    subject, lead, rows = _rows(payload, config)
    text = "\n".join([lead, ""] + [f"{label}: {value}" for label, value, _ in rows] + ["", ATTRIBUTION]) + "\n"
    e = lambda v: html.escape(str(v), quote=True)  # noqa: E731
    cells = []
    for label, value, link in rows:
        shown = f'<a href="{e(link)}" style="color:#0969da">{e(value)}</a>' if link else e(value)
        cells.append(f'<tr><td style="padding:6px 12px 6px 0;color:#57606a;vertical-align:top;white-space:nowrap">'
                     f'{e(label)}</td><td style="padding:6px 0;word-break:break-all">{shown}</td></tr>')
    body = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:16px;background:#f6f8fa;font-family:-apple-system,Segoe UI,Arial,sans-serif">'
        '<div style="max-width:600px;margin:0 auto;background:#fff;border:1px solid #d0d7de;border-radius:6px;padding:20px">'
        f'<h2 style="margin:0 0 12px;font-size:18px;color:#1f2328">{e(subject)}</h2>'
        f'<p style="margin:0 0 16px;color:#1f2328;line-height:1.5">{e(lead)}</p>'
        f'<table role="presentation" style="width:100%;border-collapse:collapse;font-size:14px">{"".join(cells)}</table>'
        f'<p style="margin:16px 0 0;color:#57606a;font-size:12px;line-height:1.5">{e(ATTRIBUTION)}</p>'
        '</div></body></html>'
    )
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = creds.sender
    msg["To"] = ", ".join(creds.recipients)
    msg["Date"] = formatdate(usegmt=True)
    msg["Message-ID"] = make_msgid(idstring="gitstreak", domain=creds.sender.split("@", 1)[1])
    msg["Auto-Submitted"] = "auto-generated"  # RFC 3834: suppress auto-replies
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    return msg


# --------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------


@dataclass
class NotificationStatus:
    status: str  # sent | skipped | not_configured | failed | uncertain
    detail: str

    def to_dict(self) -> Dict[str, str]:
        return {"status": self.status, "detail": redact(self.detail)}


SmtpFactory = Callable[..., Any]


def send(msg: EmailMessage, creds: Credentials, cfg: EmailConfig,
         smtp_factory: SmtpFactory = smtplib.SMTP_SSL) -> NotificationStatus:
    """Submit once over implicit TLS with certificate and host-name checks.
    Never retries: a failure after submission began is ``uncertain``."""
    context = ssl.create_default_context()
    stage = "connect"
    smtp = None
    try:
        smtp = smtp_factory(cfg.smtp_host, cfg.smtp_port, context=context, timeout=cfg.timeout_seconds)
        stage = "login"
        smtp.login(creds.sender, creds.password)
        stage = "send"
        refused = smtp.send_message(msg, from_addr=creds.sender, to_addrs=list(creds.recipients))
        stage = "sent"
        if refused:
            return NotificationStatus("sent", f"accepted for {len(creds.recipients) - len(refused)} of "
                                              f"{len(creds.recipients)} recipients")
        return NotificationStatus("sent", "accepted by the SMTP server (inbox delivery is not guaranteed)")
    except smtplib.SMTPAuthenticationError as exc:
        return NotificationStatus("failed", f"SMTP login rejected (code {exc.smtp_code}); check the app password")
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
        return NotificationStatus("failed", f"message refused by the SMTP server ({exc.__class__.__name__})")
    except (smtplib.SMTPException, ssl.SSLError, socket.timeout, TimeoutError, OSError) as exc:
        if stage == "send":
            return NotificationStatus("uncertain", f"connection lost while sending ({exc.__class__.__name__}); "
                                                   "not resent to avoid duplicates")
        return NotificationStatus("failed", f"could not {stage} ({exc.__class__.__name__}); nothing was sent")
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001 - quitting must never change the status
                pass


def notify_from_payload(payload: Optional[Mapping[str, Any]], config: Config, env: Mapping[str, str],
                        smtp_factory: SmtpFactory = smtplib.SMTP_SSL) -> NotificationStatus:
    cfg = config.email_notifications
    if not cfg.enabled:
        return NotificationStatus("skipped", "e-mail notifications are disabled in config.json")
    if not payload:
        return NotificationStatus("skipped", "no hand-off file: the GitStreak step did not finish")
    kind = payload.get("kind")
    if payload.get("dry_run"):
        return NotificationStatus("skipped", "dry runs never send e-mail")
    if not kind:
        return NotificationStatus("skipped", f"nothing to report for outcome {payload.get('outcome')}")
    if kind in SUCCESS_KINDS and not cfg.notify_on_success:
        return NotificationStatus("skipped", "notify_on_success is off")
    if kind in FAILURE_KINDS and not cfg.notify_on_failure:
        return NotificationStatus("skipped", "notify_on_failure is off")
    creds, problem = load_credentials(env, cfg.smtp_host)
    if creds is None:
        return NotificationStatus("not_configured", str(problem))
    return send(build_message(payload, creds, config), creds, cfg, smtp_factory)


def send_test(config: Config, env: Mapping[str, str], smtp_factory: SmtpFactory = smtplib.SMTP_SSL) -> NotificationStatus:
    creds, problem = load_credentials(env, config.email_notifications.smtp_host)
    if creds is None:
        return NotificationStatus("not_configured", str(problem))
    payload = {"kind": "test", "run_url": run_url(env)}
    return send(build_message(payload, creds, config), creds, config.email_notifications, smtp_factory)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _report(status: NotificationStatus, env: Mapping[str, str], test: bool) -> None:
    log = get_logger("email")
    label = "Test e-mail" if test else "E-mail notification"
    line = f"{label}: {status.status} - {status.detail}"
    log.info("%s", line)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        try:
            with open(summary, "a", encoding="utf-8") as fh:
                fh.write(f"\n### {label}\n\n**{status.status}**: {redact(status.detail)}\n")
        except OSError:
            pass
    if env.get("GITHUB_ACTIONS") and status.status in ("failed", "uncertain", "not_configured"):
        print(actions_annotation("warning", line))


def main(argv: Optional[List[str]] = None, env: Optional[Mapping[str, str]] = None,
         smtp_factory: SmtpFactory = smtplib.SMTP_SSL) -> int:
    parser = argparse.ArgumentParser(prog="gitstreak-email", description="GitStreak e-mail notifications")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--payload", help="Hand-off file written by src.main")
    mode.add_argument("--test", action="store_true", help="Send one clearly labelled test e-mail; changes nothing")
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args(argv)
    if env is None:
        env = dict(os.environ)
        if not env.get("GITHUB_ACTIONS"):
            env = {**read_dotenv(Path(".env")), **env}  # local convenience; real env vars win
    setup_logging("INFO")
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        _report(NotificationStatus("failed", f"configuration error: {exc}"), env, args.test)
        return 1 if args.test else 0
    if args.test:
        status = send_test(config, env, smtp_factory)
        _report(status, env, True)
        return 0 if status.status == "sent" else 1
    payload = None
    try:
        payload = json.loads(Path(args.payload).read_text(encoding="utf-8"))
    except FileNotFoundError:
        payload = None
    except (OSError, ValueError):
        _report(NotificationStatus("failed", "hand-off file unreadable; nothing sent"), env, False)
        return 0
    _report(notify_from_payload(payload, config, env, smtp_factory), env, False)
    return 0  # notification problems never change the GitStreak result


if __name__ == "__main__":
    sys.exit(main())
