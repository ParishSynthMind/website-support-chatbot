"""Failure alerts and the weekly or monthly failure report, shared by our packages.

The same file is copied into each package (no cross-repo dependency). It does three things:

1. log_failure(): every failure is appended to one JSON-lines file (the failure log).
   The format is the contract in docs/FAILURE-LOG-CONTRACT.md.
2. owner_alert(): tells the business owner at once, by email and/or SMS, through
   whichever sender the package already uses. A failed alert is logged, never raised.
3. build_report() / send_report(): a plain-English report of the window (counts, each
   failure, response times, anything still open), as text and HTML. It goes to the owner
   and, always, a blind copy to our own mailbox (our_copy_email), so we know what was missed.

The schedule is per client: "weekly", "monthly" or "off" (the care plan tiers).
"off" sends no report to anyone; failures are still logged and the owner is still alerted.

Standard library only. Python 3.9+.

    python -m <package>.failure_report send --config failure-report.json [--dry-run] [--now 2027-02-01T08:00:00Z]
    python -m <package>.failure_report preview --config failure-report.json
    python -m <package>.failure_report open --config failure-report.json
    python -m <package>.failure_report resolve --config failure-report.json --id <id> --note "what was done"
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import html
import json
import os
import smtplib
import sys
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import List, Optional

CONTRACT_VERSION = 1
OUR_COPY_EMAIL = "syntheticaiautomation@gmail.com"
SCHEDULES = ("weekly", "monthly", "off")
SEVERITIES = ("low", "medium", "high", "critical")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(text: str) -> datetime:
    dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ---- configuration ----------------------------------------------------------------

@dataclass
class FailureConfig:
    """One client's settings. Secrets (SMTP password, SMS token) are never in here: they come
    from the environment when a sender is built."""

    package: str
    client_name: str = ""
    log_path: str = "data/failures.jsonl"
    schedule: str = "monthly"  # weekly | monthly | off
    owner_email: str = ""
    owner_phone: str = ""
    alert_by: List[str] = field(default_factory=lambda: ["email"])  # any of "email", "sms"
    our_copy_email: str = OUR_COPY_EMAIL
    report_from: str = ""

    def __post_init__(self):
        self.schedule = (self.schedule or "off").strip().lower()
        if self.schedule not in SCHEDULES:
            raise ValueError(f"schedule must be one of {SCHEDULES}, got {self.schedule!r}")
        # our copy is never optional: a blank value falls back to our mailbox
        self.our_copy_email = (self.our_copy_email or "").strip() or OUR_COPY_EMAIL
        self.alert_by = [a.strip().lower() for a in self.alert_by if a.strip()]

    @classmethod
    def from_dict(cls, data: dict) -> "FailureConfig":
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        if isinstance(known.get("alert_by"), str):
            known["alert_by"] = known["alert_by"].split(",")
        return cls(**known)

    @classmethod
    def from_file(cls, path) -> "FailureConfig":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    @classmethod
    def from_env(cls, package: str, env=None) -> "FailureConfig":
        e = (env if env is not None else os.environ).get
        return cls(
            package=package,
            client_name=e("FAILURE_CLIENT_NAME", ""),
            log_path=e("FAILURE_LOG_PATH", "data/failures.jsonl"),
            schedule=e("FAILURE_REPORT_SCHEDULE", "monthly"),
            owner_email=e("FAILURE_OWNER_EMAIL", ""),
            owner_phone=e("FAILURE_OWNER_PHONE", ""),
            alert_by=e("FAILURE_ALERT_BY", "email").split(","),
            our_copy_email=e("FAILURE_OUR_COPY_EMAIL", OUR_COPY_EMAIL),
            report_from=e("FAILURE_REPORT_FROM", ""),
        )


# ---- the failure log ----------------------------------------------------------------

class FailureLog:
    """Append-only JSON lines. Two kinds of line: a "failure" (what went wrong) and an
    "update" (the owner was alerted, or it was resolved). Readers fold the updates into
    the failures, so nothing is ever rewritten and a crash can't damage earlier lines."""

    def __init__(self, path):
        self.path = Path(path)

    def _append(self, rec: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def log_failure(self, package: str, what_failed: str, severity: str = "medium", kind: str = "",
                    missed_interaction: Optional[str] = None, detail: str = "", when: Optional[datetime] = None) -> dict:
        severity = severity if severity in SEVERITIES else "medium"
        rec = {"type": "failure", "v": CONTRACT_VERSION, "id": uuid.uuid4().hex[:12],
               "timestamp": _iso(when or _now()), "package": package, "kind": kind or "other",
               "what_failed": what_failed, "severity": severity,
               "missed_interaction": missed_interaction, "detail": (detail or "")[:1000],
               "owner_alerted": False, "resolved": False}
        self._append(rec)
        return rec

    def update(self, failure_id: str, when: Optional[datetime] = None, **changes) -> dict:
        rec = {"type": "update", "v": CONTRACT_VERSION, "id": failure_id, "timestamp": _iso(when or _now())}
        rec.update(changes)
        self._append(rec)
        return rec

    def mark_alerted(self, failure_id: str, channels: List[str], when: Optional[datetime] = None) -> dict:
        return self.update(failure_id, when, owner_alerted=True, alert_channels=channels)

    def mark_resolved(self, failure_id: str, note: str = "", when: Optional[datetime] = None) -> dict:
        return self.update(failure_id, when, resolved=True, resolution=note)

    def failures(self) -> List[dict]:
        """Every failure with its updates applied, oldest first. A damaged line is skipped and counted,
        so one bad write can't hide the rest of the month."""
        found: dict = {}
        self.bad_lines = 0
        if not self.path.exists():
            return []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                self.bad_lines += 1
                continue
            if rec.get("type") == "failure":
                found[rec["id"]] = dict(rec)
            elif rec.get("type") == "update" and rec.get("id") in found:
                f = found[rec["id"]]
                if rec.get("owner_alerted") and not f.get("alerted_at"):
                    f["owner_alerted"], f["alerted_at"] = True, rec["timestamp"]
                    f["alert_channels"] = rec.get("alert_channels", [])
                if "alert_error" in rec:
                    f["alert_error"] = rec["alert_error"]
                if rec.get("resolved") and not f.get("resolved_at"):
                    f["resolved"], f["resolved_at"] = True, rec["timestamp"]
                    f["resolution"] = rec.get("resolution", "")
        return sorted(found.values(), key=lambda f: f["timestamp"])


# ---- senders (each package passes in the one it already uses) -------------------------

class ConsoleSender:
    """Prints instead of sending. The default, for demos and dry runs."""

    def __init__(self, stream=None):
        self.stream = stream or sys.stdout

    def send_email(self, to, subject, text, html_body=None, bcc=None, sender=None):
        print(f"[email] to={to} bcc={bcc} subject={subject}\n{text}", file=self.stream)

    def send_sms(self, to, text):
        print(f"[sms] to={to}\n{text}", file=self.stream)


class SMTPSender:
    """Email through any SMTP server. The password comes from the environment only."""

    def __init__(self, host, port=587, username="", password="", use_tls=True, sender="", smtp_factory=smtplib.SMTP):
        if not (host and sender):
            raise ValueError("SMTP sender needs a host and a From address")
        self.host, self.port, self.username, self.password = host, int(port), username, password
        self.use_tls, self.sender, self.smtp_factory = use_tls, sender, smtp_factory

    @classmethod
    def from_env(cls, env=None, smtp_factory=smtplib.SMTP) -> "SMTPSender":
        e = (env if env is not None else os.environ).get
        return cls(e("SMTP_HOST", ""), e("SMTP_PORT", "587"), e("SMTP_USERNAME", ""), e("SMTP_PASSWORD", ""),
                   e("SMTP_USE_TLS", "true").lower() in ("1", "true", "yes", "on"), e("SMTP_FROM", ""),
                   smtp_factory=smtp_factory)

    def build(self, to, subject, text, html_body=None, sender=None) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"], msg["From"] = subject, sender or self.sender
        msg["To"] = ", ".join(to) if isinstance(to, (list, tuple)) else to
        msg.set_content(text)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        return msg  # no Bcc header on purpose: the blind copy is added to the envelope only

    def send_email(self, to, subject, text, html_body=None, bcc=None, sender=None):
        msg = self.build(to, subject, text, html_body, sender=sender)
        rcpts = ([to] if isinstance(to, str) else list(to)) + list(bcc or [])
        with self.smtp_factory(self.host, self.port, timeout=15) as smtp:
            if self.use_tls:
                smtp.starttls()
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg, to_addrs=rcpts)


class TwilioSMSSender:
    """SMS through Twilio's REST API. The auth token comes from the environment only;
    `opener` is swappable so tests never reach the network."""

    def __init__(self, account_sid, auth_token, from_number, opener=urllib.request.urlopen):
        if not (account_sid and auth_token and from_number):
            raise ValueError("SMS sender needs TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_FROM")
        self.sid, self.token, self.from_number, self.opener = account_sid, auth_token, from_number, opener

    @classmethod
    def from_env(cls, env=None, opener=urllib.request.urlopen) -> "TwilioSMSSender":
        e = (env if env is not None else os.environ).get
        return cls(e("TWILIO_ACCOUNT_SID", ""), e("TWILIO_AUTH_TOKEN", ""), e("TWILIO_FROM", ""), opener=opener)

    def send_sms(self, to, text):
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json"
        body = urllib.parse.urlencode({"To": to, "From": self.from_number, "Body": text[:1500]}).encode()
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{self.sid}:{self.token}".encode()).decode())
        with self.opener(req, timeout=15) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Twilio replied {resp.status}")


# ---- owner alert ------------------------------------------------------------------------

def alert_text(rec: dict, config: FailureConfig) -> tuple:
    who = config.client_name or config.package
    subject = f"[{who}] Something needs you: {rec['what_failed']}"
    when = rec["timestamp"].replace("T", " ").replace("Z", " UTC")
    lines = [f"{rec['what_failed']}.", f"When: {when}", f"How serious: {rec['severity']}"]
    if rec.get("missed_interaction"):
        lines.append(f"Customer affected: {rec['missed_interaction']}")
    if rec.get("detail"):
        lines.append(f"Detail: {rec['detail']}")
    lines.append("This is logged and will be in your next failure report.")
    return subject, "\n".join(lines)


def owner_alert(log: FailureLog, rec: dict, config: FailureConfig, email_sender=None, sms_sender=None,
                when: Optional[datetime] = None) -> List[str]:
    """Alert the owner about one failure on every configured channel. Returns the channels that
    worked. Never raises: an alert that fails is written to the log so the report shows it."""
    subject, text = alert_text(rec, config)
    sent, errors = [], []
    if "email" in config.alert_by:
        if email_sender is None or not config.owner_email:
            errors.append("email: no owner email or no email sender configured")
        else:
            try:
                email_sender.send_email(config.owner_email, subject, text, sender=config.report_from or None)
                sent.append("email")
            except Exception as exc:
                errors.append(f"email: {type(exc).__name__}: {exc}"[:300])
    if "sms" in config.alert_by:
        if sms_sender is None or not config.owner_phone:
            errors.append("sms: no owner phone or no SMS sender configured")
        else:
            try:
                sms_sender.send_sms(config.owner_phone, f"{subject}\n{text}"[:600])
                sent.append("sms")
            except Exception as exc:
                errors.append(f"sms: {type(exc).__name__}: {exc}"[:300])
    if sent:
        log.mark_alerted(rec["id"], sent, when)
        rec["owner_alerted"] = True
    if errors:
        log.update(rec["id"], when, alert_error="; ".join(errors))
    return sent


def record_and_alert(config: FailureConfig, what_failed: str, severity: str = "medium", kind: str = "",
                     missed_interaction: Optional[str] = None, detail: str = "", email_sender=None, sms_sender=None,
                     log: Optional[FailureLog] = None, when: Optional[datetime] = None) -> dict:
    """The one call a package makes at a failure point: log it, then alert the owner."""
    log = log or FailureLog(config.log_path)
    rec = log.log_failure(config.package, what_failed, severity, kind, missed_interaction, detail, when)
    owner_alert(log, rec, config, email_sender, sms_sender, when)
    return rec


# ---- the report -------------------------------------------------------------------------

def report_window(schedule: str, now: Optional[datetime] = None) -> Optional[tuple]:
    """The period a report covers, as (start, end), end exclusive, in UTC.
    weekly: the 7 whole days before today. monthly: the whole previous calendar month. off: None."""
    if schedule == "off":
        return None
    now = (now or _now()).astimezone(timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if schedule == "weekly":
        return today - timedelta(days=7), today
    if schedule == "monthly":
        end = today.replace(day=1)
        start = (end - timedelta(days=1)).replace(day=1)
        return start, end
    raise ValueError(f"schedule must be one of {SCHEDULES}, got {schedule!r}")


def _fmt_minutes(minutes: float) -> str:
    mins = max(0, int(minutes))
    if mins < 1:
        return "under 1 min"
    if mins < 60:
        return f"{mins} min"
    hours, mins = divmod(mins, 60)
    if hours < 48:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{hours // 24} days {hours % 24} h"


def _duration(a: str, b: str) -> str:
    return _fmt_minutes(_minutes(a, b))


def _minutes(a: str, b: str) -> float:
    return (parse_time(b) - parse_time(a)).total_seconds() / 60


@dataclass
class Report:
    subject: str
    text: str
    html: str
    window: tuple
    in_window: list
    still_open: list


def build_report(log: FailureLog, config: FailureConfig, now: Optional[datetime] = None) -> Optional[Report]:
    window = report_window(config.schedule, now)
    if window is None:
        return None
    start, end = window
    everything = log.failures()
    in_window = [f for f in everything if start <= parse_time(f["timestamp"]) < end]
    older_open = [f for f in everything if parse_time(f["timestamp"]) < start and not f.get("resolved")]
    who = config.client_name or config.package
    label = ("the week " if config.schedule == "weekly" else "") + (
        f"{start:%d %b %Y} to {(end - timedelta(days=1)):%d %b %Y}" if config.schedule == "weekly" else f"{start:%B %Y}")
    resolved = [f for f in in_window if f.get("resolved")]
    alerted = [f for f in in_window if f.get("owner_alerted")]
    missed = [f for f in in_window if f.get("missed_interaction")]
    open_now = [f for f in in_window if not f.get("resolved")] + older_open
    alert_mins = [_minutes(f["timestamp"], f["alerted_at"]) for f in alerted if f.get("alerted_at")]
    fix_mins = [_minutes(f["timestamp"], f["resolved_at"]) for f in resolved if f.get("resolved_at")]

    def mins_text(vals):
        if not vals:
            return "none to measure"
        vals = sorted(vals)
        mid = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
        return f"typical {_fmt_minutes(mid)}, longest {_fmt_minutes(vals[-1])}"

    if not in_window:
        headline = f"Nothing went wrong in {label}."
    else:
        headline = (f"{len(in_window)} thing{'s' if len(in_window) != 1 else ''} went wrong in {label}: "
                    f"{len(resolved)} fixed, {len(in_window) - len(resolved)} still open. "
                    f"{len(missed)} affected a customer. The owner was alerted about {len(alerted)} of {len(in_window)}.")
    subject = f"{who}: {config.schedule} failure report, {label}"
    summary = [
        ("Failures", str(len(in_window))),
        ("Fixed", str(len(resolved))),
        ("Still open (including earlier ones)", str(len(open_now))),
        ("Customers affected", str(len(missed))),
        ("Owner alerted", f"{len(alerted)} of {len(in_window)}"),
        ("Time to alert the owner", mins_text(alert_mins)),
        ("Time to fix", mins_text(fix_mins)),
    ]
    by_sev = {s: sum(f["severity"] == s for f in in_window) for s in SEVERITIES}

    def row(f):
        alert = (f"yes, after {_duration(f['timestamp'], f['alerted_at'])}" if f.get("alerted_at")
                 else "NO" + (f" ({f['alert_error']})" if f.get("alert_error") else ""))
        fixed = f"yes, after {_duration(f['timestamp'], f['resolved_at'])}" if f.get("resolved_at") else "NOT YET"
        return {"when": f["timestamp"].replace("T", " ").replace("Z", " UTC"), "what": f["what_failed"],
                "severity": f["severity"], "customer": f.get("missed_interaction") or "none",
                "alerted": alert, "fixed": fixed}

    rows = [row(f) for f in in_window]
    open_rows = [row(f) for f in open_now]

    t = [subject, "", headline, ""]
    t += [f"{k}: {v}" for k, v in summary]
    t.append("By severity: " + ", ".join(f"{v} {k}" for k, v in by_sev.items() if v) if in_window else "By severity: none")
    if rows:
        t += ["", "Each failure:"]
        for r in rows:
            t.append(f"- {r['when']}: {r['what']} ({r['severity']}). Customer: {r['customer']}. "
                     f"Owner alerted: {r['alerted']}. Fixed: {r['fixed']}.")
    if open_rows:
        t += ["", "Still open, needs doing:"]
        t += [f"- {r['when']}: {r['what']}. Customer: {r['customer']}." for r in open_rows]
    if getattr(log, "bad_lines", 0):
        t += ["", f"Warning: {log.bad_lines} line(s) of the failure log could not be read and are not counted."]
    t += ["", f"Report window {_iso(start)} to {_iso(end)} (UTC). Sent by the {config.package} package."]

    e = html.escape
    h = ["<!doctype html><html><body style=\"font-family:Arial,sans-serif;max-width:720px;color:#1a1a1a\">",
         f"<h2 style=\"margin-bottom:4px\">{e(subject)}</h2>", f"<p style=\"font-size:16px\"><b>{e(headline)}</b></p>",
         "<table cellpadding=\"6\" style=\"border-collapse:collapse\">"]
    h += [f"<tr><td style=\"border-bottom:1px solid #ddd\">{e(k)}</td><td style=\"border-bottom:1px solid #ddd\"><b>{e(v)}</b></td></tr>"
          for k, v in summary]
    h.append("</table>")
    cols = ("when", "what", "severity", "customer", "alerted", "fixed")
    heads = ("When", "What failed", "Severity", "Customer affected", "Owner alerted", "Fixed")
    for title, rs in (("Each failure", rows), ("Still open, needs doing", open_rows)):
        if rs:
            h.append(f"<h3>{e(title)}</h3><table cellpadding=\"6\" style=\"border-collapse:collapse;font-size:14px\"><tr>")
            h += [f"<th align=\"left\" style=\"background:#f2f2f2\">{x}</th>" for x in heads]
            h.append("</tr>")
            for r in rs:
                h.append("<tr>" + "".join(f"<td style=\"border-bottom:1px solid #eee\">{e(r[c])}</td>" for c in cols) + "</tr>")
            h.append("</table>")
    if getattr(log, "bad_lines", 0):
        h.append(f"<p style=\"color:#b00\">Warning: {log.bad_lines} line(s) of the failure log could not be read.</p>")
    h.append(f"<p style=\"color:#777;font-size:12px\">Report window {_iso(start)} to {_iso(end)} (UTC). "
             f"Sent by the {e(config.package)} package.</p></body></html>")
    return Report(subject, "\n".join(t), "".join(h), window, in_window, open_now)


def report_recipients(config: FailureConfig) -> tuple:
    """(to, bcc). Our copy is always there: as a blind copy when the owner gets it, or as the
    only recipient when no owner email is set."""
    if config.owner_email:
        return config.owner_email, [config.our_copy_email]
    return config.our_copy_email, []


def send_report(config: FailureConfig, email_sender, log: Optional[FailureLog] = None,
                now: Optional[datetime] = None) -> Optional[Report]:
    """Build and send the report for the configured schedule. "off" sends nothing and returns None."""
    if config.schedule == "off":
        return None
    log = log or FailureLog(config.log_path)
    report = build_report(log, config, now)
    to, bcc = report_recipients(config)
    email_sender.send_email(to, report.subject, report.text, html_body=report.html, bcc=bcc,
                            sender=config.report_from or None)
    return report


# ---- command line (the schedule runner) --------------------------------------------------

def main(argv=None, email_sender=None) -> int:
    p = argparse.ArgumentParser(description="Send (or preview) the failure report for one client.")
    p.add_argument("action", choices=["send", "preview", "open", "resolve"])
    p.add_argument("--config", required=True, help="the client's failure-report JSON config")
    p.add_argument("--now", default=None, help="pretend it is this time (ISO, UTC), to re-send a past period")
    p.add_argument("--dry-run", action="store_true", help="send: print instead of emailing")
    p.add_argument("--id", help="resolve: the failure id (see 'open')")
    p.add_argument("--note", default="", help="resolve: what was done")
    args = p.parse_args(argv)
    config = FailureConfig.from_file(args.config)
    now = parse_time(args.now) if args.now else None
    log = FailureLog(config.log_path)
    if args.action == "open":
        for f in log.failures():
            if not f.get("resolved"):
                print(f"{f['id']}  {f['timestamp']}  {f['severity']:<8} {f['what_failed']}")
        return 0
    if args.action == "resolve":
        if not args.id or args.id not in {f["id"] for f in log.failures()}:
            print(f"no failure with id {args.id!r} in {config.log_path}", file=sys.stderr)
            return 1
        log.mark_resolved(args.id, args.note, now)
        print(f"marked {args.id} resolved")
        return 0
    if config.schedule == "off":
        print("schedule is off for this client: no report")
        return 0
    if args.action == "preview":
        print(build_report(log, config, now).text)
        return 0
    sender = email_sender or (ConsoleSender() if args.dry_run else SMTPSender.from_env())
    report = send_report(config, sender, log=log, now=now)
    to, bcc = report_recipients(config)
    print(f"sent {config.schedule} report ({len(report.in_window)} failures) to {to}" + (f", bcc {bcc[0]}" if bcc else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
