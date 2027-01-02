"""Failure alerts for the chatbot: where it fails, and what it tells the owner.

Every failure below is written to the failure log (data/failures.jsonl, format in
docs/FAILURE-LOG-CONTRACT.md) and the owner is alerted by email and/or SMS:

- provider error: the AI provider call raised an error
- timeout: the AI provider call timed out
- empty answer: the provider said "answered" but sent no text
- handover alert failed: a visitor asked for a person and the team's notification could not be sent
- handover got no human reply: a handover is still unanswered after FAILURE_HANDOVER_REPLY_HOURS (default 24)

The team marks a handover as answered with `python -m app.failure_watch replied LEAD_ID`;
`python -m app.failure_watch check` (run every 15 minutes by cron) raises the ones left unanswered,
and `python -m app.failure_watch report` sends the weekly or monthly failure report.

Settings come from FAILURE_* environment variables (see .env.example). Email goes through the same
SMTP settings as the handover notifier when NOTIFIER=smtp, SMS through Twilio when
TWILIO_ACCOUNT_SID is set; otherwise alerts are printed to the server log.
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import failure_report as fr

PACKAGE = "website-support-chatbot"


def _question(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= 120 else text[:117] + "..."


class FailureWatch:
    def __init__(self, config: fr.FailureConfig, email_sender=None, sms_sender=None, reply_hours: float = 24.0):
        self.config = config
        self.log = fr.FailureLog(config.log_path)
        self.email_sender, self.sms_sender = email_sender, sms_sender
        self.reply_hours = reply_hours
        self.replies_path = Path(config.log_path).parent / "handover_replies.jsonl"

    def _record(self, what, severity, kind, missed, detail="", when=None):
        return fr.record_and_alert(self.config, what, severity, kind, missed, detail, email_sender=self.email_sender,
                                   sms_sender=self.sms_sender, log=self.log, when=when)

    # ---- /chat ----
    def provider_failed(self, question: str, exc: BaseException) -> dict:
        name = type(exc).__name__
        timed_out = isinstance(exc, TimeoutError) or "timeout" in name.lower() or "timed out" in str(exc).lower()
        kind, what = ("timeout", "AI provider timed out") if timed_out else ("provider_error", "AI provider error")
        return self._record(f"{what}, a visitor got the 'not available' reply", "high", kind,
                            f"website visitor asked: {_question(question)}", f"{name}: {exc}"[:1000])

    def empty_answer(self, question: str) -> dict:
        return self._record("AI provider sent an empty answer, a visitor got the 'not available' reply", "medium",
                            "empty_answer", f"website visitor asked: {_question(question)}")

    # ---- /handover ----
    def handover_alert_failed(self, lead: dict, exc: BaseException) -> dict:
        return self._record(f"Handover notification failed: the team was not told about lead #{lead['id']}", "critical",
                            "handover_alert_failed", f"lead #{lead['id']}, {lead['name']}: {_question(lead['question'])}",
                            f"{type(exc).__name__}: {exc}"[:1000])

    # ---- handovers with no human reply ----
    def _replied(self) -> dict:
        found = {}
        if self.replies_path.exists():
            for line in self.replies_path.read_text(encoding="utf-8").splitlines():
                try:
                    rec = json.loads(line)
                    found[int(rec["lead_id"])] = rec["at"]
                except (ValueError, KeyError, TypeError):
                    continue
        return found

    def mark_replied(self, lead_id: int, when: Optional[datetime] = None) -> None:
        """A person answered this handover. Also resolves its 'no reply' failure if one was raised."""
        when = when or datetime.now(timezone.utc)
        self.replies_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.replies_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"lead_id": int(lead_id), "at": fr._iso(when)}) + "\n")
        for f in self.log.failures():
            if f["kind"] == "handover_no_reply" and f["detail"] == f"lead #{int(lead_id)}" and not f.get("resolved"):
                self.log.mark_resolved(f["id"], "a person replied", when)

    def check_unreplied(self, store, now: Optional[datetime] = None) -> list:
        """Raise a failure, once, for every handover older than the limit that nobody has marked as replied."""
        now = now or datetime.now(timezone.utc)
        limit = now - timedelta(hours=self.reply_hours)
        replied = self._replied()
        already = {f["detail"] for f in self.log.failures() if f["kind"] == "handover_no_reply"}
        raised = []
        for lead in store.list_leads():
            created = fr.parse_time(lead["created_at"])
            if created > limit or lead["id"] in replied or f"lead #{lead['id']}" in already:
                continue
            hours = int((now - created).total_seconds() // 3600)
            raised.append(self._record(
                f"Handover not answered: lead #{lead['id']} has waited {hours} h for a person", "high",
                "handover_no_reply", f"lead #{lead['id']}, {lead['name']} ({lead['email']}): {_question(lead['question'])}",
                f"lead #{lead['id']}", when=now))
        return raised


def _senders(settings, env):
    email = sms = None
    if getattr(settings, "notifier", "") == "smtp" and settings.smtp_host and settings.smtp_from:
        email = fr.SMTPSender(settings.smtp_host, settings.smtp_port, settings.smtp_username, settings.smtp_password,
                              settings.smtp_use_tls, settings.smtp_from)
    if env.get("TWILIO_ACCOUNT_SID"):
        sms = fr.TwilioSMSSender.from_env(env)
    console = fr.ConsoleSender(sys.stderr)
    return email or console, sms or console


def make_watch(settings, env=None) -> FailureWatch:
    env = env if env is not None else os.environ
    config = fr.FailureConfig.from_env(PACKAGE, env)
    if not env.get("FAILURE_LOG_PATH"):
        config.log_path = str(Path(settings.database_path).parent / "failures.jsonl")
    if not config.client_name:
        config.client_name = settings.company_name
    email, sms = _senders(settings, env)
    return FailureWatch(config, email, sms, float(env.get("FAILURE_HANDOVER_REPLY_HOURS", "24")))


def main(argv=None, watch=None, store=None) -> int:
    p = argparse.ArgumentParser(description="Handover replies: mark one as answered, or raise the unanswered ones.")
    sub = p.add_subparsers(dest="action", required=True)
    sub.add_parser("check", help="raise a failure for every handover left unanswered past the limit")
    r = sub.add_parser("replied", help="a person has answered this handover")
    r.add_argument("lead_id", type=int)
    rep = sub.add_parser("report", help="send the weekly or monthly failure report (FAILURE_REPORT_SCHEDULE)")
    rep.add_argument("--dry-run", action="store_true", help="print it instead of emailing")
    rep.add_argument("--now", default=None, help="pretend it is this time (ISO, UTC)")
    args = p.parse_args(argv)
    if watch is None or store is None:
        from .config import Settings
        from .store import Store

        settings = Settings.from_env()
        watch = watch or make_watch(settings)
        store = store or Store(settings.database_path)
    if args.action == "report":
        if watch.config.schedule == "off":
            print("FAILURE_REPORT_SCHEDULE is off: no report")
            return 0
        sender = fr.ConsoleSender() if args.dry_run else watch.email_sender
        report = fr.send_report(watch.config, sender, log=watch.log, now=fr.parse_time(args.now) if args.now else None)
        to, bcc = fr.report_recipients(watch.config)
        print(f"sent {watch.config.schedule} report ({len(report.in_window)} failures) to {to}"
              + (f", bcc {bcc[0]}" if bcc else ""))
        return 0
    if args.action == "replied":
        watch.mark_replied(args.lead_id)
        print(f"lead #{args.lead_id} marked as answered")
        return 0
    raised = watch.check_unreplied(store)
    print(f"{len(raised)} handover(s) newly flagged as unanswered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
