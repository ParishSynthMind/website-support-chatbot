"""The shared failure log and report (failure_report.py). Nothing is really sent: every
email and SMS sender here is a fake that records what it was given."""
import json
from datetime import datetime, timezone

import pytest

from app import failure_report as fr


def T(*args):
    return datetime(*args, tzinfo=timezone.utc)


class FakeSender:
    def __init__(self, fail=False):
        self.emails, self.sms, self.fail = [], [], fail

    def send_email(self, to, subject, text, html_body=None, bcc=None, sender=None):
        if self.fail:
            raise ConnectionError("smtp down")
        self.emails.append({"to": to, "subject": subject, "text": text, "html": html_body, "bcc": bcc or []})

    def send_sms(self, to, text):
        if self.fail:
            raise ConnectionError("sms down")
        self.sms.append({"to": to, "text": text})


@pytest.fixture
def cfg(tmp_path):
    return fr.FailureConfig(package="test-package", client_name="Acme Dental", log_path=str(tmp_path / "failures.jsonl"),
                            owner_email="owner@acme.test", owner_phone="+971500000000", alert_by=["email", "sms"],
                            schedule="monthly")


@pytest.fixture
def log(cfg):
    return fr.FailureLog(cfg.log_path)


def test_failure_is_logged_in_the_contract_format(cfg, log):
    rec = log.log_failure(cfg.package, "Lead not answered", "high", "lead_unanswered", "Sam, web form", "no reply in 5 min",
                          when=T(2026, 12, 3, 9, 0))
    line = json.loads(open(cfg.log_path).read().splitlines()[0])
    for key in ("type", "v", "id", "timestamp", "package", "kind", "what_failed", "severity",
                "missed_interaction", "detail", "owner_alerted", "resolved"):
        assert key in line
    assert line["type"] == "failure" and line["v"] == fr.CONTRACT_VERSION
    assert line["timestamp"] == "2026-12-03T09:00:00Z"
    assert line["missed_interaction"] == "Sam, web form"
    assert line["owner_alerted"] is False and line["resolved"] is False
    assert rec["id"] == line["id"]


def test_unknown_severity_becomes_medium(log):
    assert log.log_failure("p", "x", "apocalyptic")["severity"] == "medium"


def test_owner_alert_fires_on_email_and_sms_and_is_recorded(cfg, log):
    sender = FakeSender()
    rec = fr.record_and_alert(cfg, "Chat provider error", "high", "provider_error", "visitor asked about refunds",
                              email_sender=sender, sms_sender=sender, log=log)
    assert sender.emails[0]["to"] == "owner@acme.test"
    assert "Chat provider error" in sender.emails[0]["subject"]
    assert "visitor asked about refunds" in sender.emails[0]["text"]
    assert sender.sms[0]["to"] == "+971500000000"
    f = log.failures()[0]
    assert f["id"] == rec["id"] and f["owner_alerted"] is True and f["alert_channels"] == ["email", "sms"]


def test_a_failed_alert_is_logged_not_raised(cfg, log):
    rec = fr.record_and_alert(cfg, "Webhook failed", email_sender=FakeSender(fail=True), sms_sender=None, log=log)
    f = log.failures()[0]
    assert f["id"] == rec["id"] and f["owner_alerted"] is False
    assert "smtp down" in f["alert_error"] and "sms: no owner phone or no SMS sender" in f["alert_error"]


def test_report_contains_each_failure_with_response_times(cfg, log):
    s = FakeSender()
    a = fr.record_and_alert(cfg, "Chat provider timeout", "high", "timeout", "visitor asked about opening hours",
                            email_sender=s, log=log, when=T(2026, 12, 5, 10, 0))
    log.mark_resolved(a["id"], "provider back", when=T(2026, 12, 5, 12, 30))
    fr.record_and_alert(cfg, "Push to Xero failed", "medium", "push_failed", email_sender=s, log=log, when=T(2026, 12, 20))
    rep = fr.build_report(log, cfg, now=T(2027, 1, 1, 8))
    assert "2 things went wrong in December 2026: 1 fixed, 1 still open" in rep.text
    assert "Chat provider timeout" in rep.text and "Push to Xero failed" in rep.text
    assert "visitor asked about opening hours" in rep.text
    assert "Fixed: yes, after 2 h 30 min" in rep.text
    assert "Time to fix: typical 2 h 30 min, longest 2 h 30 min" in rep.text
    assert "Still open, needs doing:" in rep.text
    assert "<table" in rep.html and "Push to Xero failed" in rep.html


def test_older_unresolved_failures_stay_on_the_report(cfg, log):
    log.log_failure(cfg.package, "Old webhook failure", when=T(2026, 10, 2))
    rep = fr.build_report(log, cfg, now=T(2027, 1, 1))
    assert rep.in_window == [] and "Nothing went wrong in December 2026." in rep.text
    assert "Old webhook failure" in rep.text and "Still open (including earlier ones): 1" in rep.text


def test_report_html_is_escaped(cfg, log):
    log.log_failure(cfg.package, "<script>alert(1)</script>", when=T(2026, 12, 2))
    rep = fr.build_report(log, cfg, now=T(2027, 1, 1))
    assert "<script>" not in rep.html and "&lt;script&gt;" in rep.html


def test_our_copy_is_always_a_blind_copy(cfg, log):
    s = FakeSender()
    fr.send_report(cfg, s, log=log, now=T(2027, 1, 1))
    assert s.emails[0]["to"] == "owner@acme.test"
    assert s.emails[0]["bcc"] == ["syntheticaiautomation@gmail.com"]


def test_our_copy_cannot_be_blanked(tmp_path):
    c = fr.FailureConfig(package="p", log_path=str(tmp_path / "f.jsonl"), owner_email="o@x.test", our_copy_email="  ")
    assert c.our_copy_email == "syntheticaiautomation@gmail.com"
    c2 = fr.FailureConfig.from_env("p", env={"FAILURE_OUR_COPY_EMAIL": ""})
    assert c2.our_copy_email == "syntheticaiautomation@gmail.com"


def test_no_owner_email_still_reaches_us(tmp_path):
    c = fr.FailureConfig(package="p", log_path=str(tmp_path / "f.jsonl"))
    s = FakeSender()
    fr.send_report(c, s, now=T(2027, 1, 1))
    assert s.emails[0]["to"] == "syntheticaiautomation@gmail.com"


def test_schedule_off_sends_nothing(cfg, log, tmp_path, capsys):
    cfg.schedule = "off"
    log.log_failure(cfg.package, "Something broke", when=T(2026, 12, 2))
    s = FakeSender()
    assert fr.send_report(cfg, s, log=log, now=T(2027, 1, 1)) is None
    assert fr.build_report(log, cfg, now=T(2027, 1, 1)) is None
    conf = tmp_path / "c.json"
    conf.write_text(json.dumps({"package": "p", "schedule": "off", "log_path": cfg.log_path, "owner_email": "o@x.test"}))
    assert fr.main(["send", "--config", str(conf)], email_sender=s) == 0
    assert s.emails == [] and s.sms == []
    assert "schedule is off" in capsys.readouterr().out


def test_bad_schedule_is_refused():
    with pytest.raises(ValueError):
        fr.FailureConfig(package="p", schedule="daily")


def test_weekly_window_is_the_seven_days_before_today():
    start, end = fr.report_window("weekly", T(2027, 1, 4, 8, 15))  # a Monday morning
    assert (start, end) == (T(2026, 12, 28), T(2027, 1, 4))


def test_monthly_window_is_the_whole_previous_month():
    assert fr.report_window("monthly", T(2027, 1, 1, 8)) == (T(2026, 12, 1), T(2027, 1, 1))
    assert fr.report_window("monthly", T(2027, 3, 1)) == (T(2027, 2, 1), T(2027, 3, 1))
    assert fr.report_window("off", T(2027, 3, 1)) is None


def test_weekly_and_monthly_reports_pick_the_right_failures(cfg, log):
    log.log_failure(cfg.package, "Early December", when=T(2026, 12, 2))
    log.log_failure(cfg.package, "Last week", when=T(2026, 12, 29))
    log.log_failure(cfg.package, "Today, next report", when=T(2027, 1, 4, 7))
    cfg.schedule = "weekly"
    weekly = fr.build_report(log, cfg, now=T(2027, 1, 4, 8))
    assert [f["what_failed"] for f in weekly.in_window] == ["Last week"]
    cfg.schedule = "monthly"
    monthly = fr.build_report(log, cfg, now=T(2027, 1, 4, 8))
    assert [f["what_failed"] for f in monthly.in_window] == ["Early December", "Last week"]


def test_a_damaged_line_is_skipped_and_reported(cfg, log):
    log.log_failure(cfg.package, "Good line", when=T(2026, 12, 2))
    with open(cfg.log_path, "a") as fh:
        fh.write("{not json\n")
    rep = fr.build_report(log, cfg, now=T(2027, 1, 1))
    assert len(rep.in_window) == 1 and "1 line(s) of the failure log could not be read" in rep.text


def test_smtp_sender_keeps_the_blind_copy_blind():
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            sent["host"] = host

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg, to_addrs):
            sent["msg"], sent["rcpts"] = msg, to_addrs

    s = fr.SMTPSender("smtp.test", 587, "u", "p", True, "alerts@acme.test", smtp_factory=FakeSMTP)
    s.send_email("owner@acme.test", "Report", "text", "<p>html</p>", bcc=["syntheticaiautomation@gmail.com"])
    assert sent["rcpts"] == ["owner@acme.test", "syntheticaiautomation@gmail.com"]
    assert "Bcc" not in sent["msg"] and "syntheticaiautomation" not in sent["msg"].as_string()


def test_sms_sender_never_touches_the_network():
    calls = []

    class Resp:
        status = 201

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        calls.append(req)
        return Resp()

    s = fr.TwilioSMSSender("AC123", "tok", "+15550000000", opener=opener)
    s.send_sms("+971500000000", "hello")
    assert calls and "AC123/Messages.json" in calls[0].full_url and b"To=%2B971500000000" in calls[0].data


def test_cli_dry_run_prints_and_sends_nothing(cfg, log, tmp_path, capsys):
    log.log_failure(cfg.package, "Something broke", when=T(2026, 12, 2))
    conf = tmp_path / "c.json"
    conf.write_text(json.dumps({"package": "p", "schedule": "monthly", "log_path": cfg.log_path,
                                "owner_email": "o@x.test"}))
    assert fr.main(["send", "--config", str(conf), "--dry-run", "--now", "2027-01-01T08:00:00Z"]) == 0
    out = capsys.readouterr().out
    assert "Something broke" in out and "bcc syntheticaiautomation@gmail.com" in out


def test_cli_open_and_resolve(cfg, log, tmp_path, capsys):
    rec = log.log_failure(cfg.package, "Webhook failed", when=T(2026, 12, 2))
    conf = tmp_path / "c.json"
    conf.write_text(json.dumps({"package": "p", "schedule": "monthly", "log_path": cfg.log_path}))
    assert fr.main(["open", "--config", str(conf)]) == 0
    assert rec["id"] in capsys.readouterr().out
    assert fr.main(["resolve", "--config", str(conf), "--id", "nope"]) == 1
    assert fr.main(["resolve", "--config", str(conf), "--id", rec["id"], "--note", "re-sent"]) == 0
    assert log.failures()[0]["resolved"] is True and log.failures()[0]["resolution"] == "re-sent"
