"""Failure alerts at the chatbot's real failure points: provider error, timeout, empty answer,
a handover the team was never told about, and a handover nobody replied to. The AI provider,
the notifier and the owner's email and SMS are fakes; nothing is sent."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import failure_report as fr
from app import failure_watch as fw
from app.config import Settings
from app.llm import AnswerResult
from app.main import create_app
from app.store import Store
from tests.conftest import FakeAnswerer, FakeClock, FakeNotifier
from tests.test_failure_report import FakeSender


@pytest.fixture
def sender():
    return FakeSender()


@pytest.fixture
def watch(tmp_path, sender):
    cfg = fr.FailureConfig(package="website-support-chatbot", client_name="Orbitly", log_path=str(tmp_path / "failures.jsonl"),
                           owner_email="owner@orbitly.test", owner_phone="+971500000002", alert_by=["email", "sms"])
    return fw.FailureWatch(cfg, sender, sender, reply_hours=24)


@pytest.fixture
def make(tmp_path, watch):
    def _make(notifier=None):
        settings = Settings(database_path=tmp_path / "t.sqlite3")
        answerer = FakeAnswerer()
        store = Store(settings.database_path)
        app = create_app(settings, answerer=answerer, notifier=notifier or FakeNotifier(), store=store,
                         clock=FakeClock(), failure_watch=watch)
        c = TestClient(app)
        c.answerer, c.store = answerer, store
        return c
    return _make


def ask(c, text="How much is the Growth plan?"):
    return c.post("/chat", json={"message": text}).json()


def test_provider_error_is_logged_and_the_owner_alerted(make, watch, sender):
    c = make()
    c.answerer.error = RuntimeError("500 from provider")
    assert ask(c)["status"] == "unavailable"
    [f] = watch.log.failures()
    assert f["kind"] == "provider_error" and f["severity"] == "high" and f["owner_alerted"] is True
    assert "How much is the Growth plan?" in f["missed_interaction"] and "500 from provider" in f["detail"]
    assert "AI provider error" in sender.emails[0]["subject"] and sender.sms[0]["to"] == "+971500000002"


def test_timeout_is_its_own_kind(make, watch):
    c = make()
    c.answerer.error = TimeoutError("read timed out")
    ask(c)
    assert watch.log.failures()[0]["kind"] == "timeout"


def test_empty_answer_is_a_failure_and_the_visitor_is_offered_a_person(make, watch):
    c = make()
    c.answerer.next = AnswerResult("answered", "   ", [1], 100, 0)
    body = ask(c)
    assert body["status"] == "unavailable" and body["offer_handover"] is True
    assert watch.log.failures()[0]["kind"] == "empty_answer"


def test_a_good_answer_logs_nothing(make, watch, sender):
    c = make()
    assert ask(c)["status"] == "answered"
    assert watch.log.failures() == [] and sender.emails == []


def test_a_handover_the_team_never_heard_about_is_critical(make, watch, sender):
    c = make(notifier=FakeNotifier(error=ConnectionError("smtp refused")))
    r = c.post("/handover", json={"name": "Sam", "email": "sam@visitor.test", "question": "Can I get a refund?"})
    assert r.json()["ok"] is True  # the visitor is still told it is saved
    [f] = watch.log.failures()
    assert f["kind"] == "handover_alert_failed" and f["severity"] == "critical"
    assert "Sam" in f["missed_interaction"] and "smtp refused" in f["detail"] and f["owner_alerted"] is True


def _lead(store, name="Sam"):
    return store.add_lead(name, f"{name.lower()}@visitor.test", "Can I get a refund?", "visitor_request", [])


def test_handover_with_no_reply_past_the_limit_is_raised_once(tmp_path, watch, sender):
    store = Store(tmp_path / "s.sqlite3")
    lead = _lead(store)
    created = fr.parse_time(store.get_lead(lead)["created_at"])
    assert watch.check_unreplied(store, now=created + timedelta(hours=23)) == []
    [f] = watch.check_unreplied(store, now=created + timedelta(hours=25))
    assert f["kind"] == "handover_no_reply" and "waited 25 h" in f["what_failed"]
    assert "sam@visitor.test" in f["missed_interaction"]
    assert watch.check_unreplied(store, now=created + timedelta(hours=30)) == []  # not raised twice
    assert len(sender.emails) == 1


def test_a_replied_handover_is_never_raised(tmp_path, watch):
    store = Store(tmp_path / "s.sqlite3")
    lead = _lead(store)
    watch.mark_replied(lead)
    created = fr.parse_time(store.get_lead(lead)["created_at"])
    assert watch.check_unreplied(store, now=created + timedelta(days=3)) == []


def test_a_late_reply_resolves_the_failure_and_the_report_shows_the_time(tmp_path, watch):
    store = Store(tmp_path / "s.sqlite3")
    lead = _lead(store)
    created = fr.parse_time(store.get_lead(lead)["created_at"])
    watch.check_unreplied(store, now=created + timedelta(hours=25))
    watch.mark_replied(lead, when=created + timedelta(hours=26))
    [f] = watch.log.failures()
    assert f["resolved"] is True and f["resolution"] == "a person replied"
    watch.config.schedule = "weekly"
    rep = fr.build_report(watch.log, watch.config, now=created + timedelta(days=8))
    assert "Handover not answered" in rep.text and "Fixed: yes, after 1 h" in rep.text


def test_report_of_chat_failures_goes_to_owner_with_our_blind_copy(make, watch):
    c = make()
    c.answerer.error = RuntimeError("provider down")
    ask(c)
    now = datetime.now(timezone.utc)
    next_month = datetime(now.year + (now.month == 12), now.month % 12 + 1, 1, 8, tzinfo=timezone.utc)
    s = FakeSender()
    rep = fr.send_report(watch.config, s, log=watch.log, now=next_month)
    assert "AI provider error" in rep.text
    assert s.emails[0]["to"] == "owner@orbitly.test" and s.emails[0]["bcc"] == ["syntheticaiautomation@gmail.com"]


def test_schedule_off_sends_no_report_but_still_alerts_at_the_time(make, watch, sender):
    watch.config.schedule = "off"
    c = make()
    c.answerer.error = RuntimeError("provider down")
    ask(c)
    assert len(sender.emails) == 1  # the owner alert at the time
    s = FakeSender()
    assert fr.send_report(watch.config, s, log=watch.log) is None and s.emails == []


def test_default_watch_logs_next_to_the_database_and_uses_console(tmp_path):
    w = fw.make_watch(Settings(database_path=tmp_path / "db" / "x.sqlite3"), env={})
    assert w.config.log_path == str(tmp_path / "db" / "failures.jsonl")
    assert w.config.client_name == "Orbitly" and isinstance(w.email_sender, fr.ConsoleSender)
    assert w.config.our_copy_email == "syntheticaiautomation@gmail.com" and w.config.schedule == "monthly"


def test_cli_replied_and_check(tmp_path, watch, capsys):
    store = Store(tmp_path / "s.sqlite3")
    lead = _lead(store)
    assert fw.main(["replied", str(lead)], watch=watch, store=store) == 0
    assert fw.main(["check"], watch=watch, store=store) == 0
    assert "0 handover(s) newly flagged" in capsys.readouterr().out


def test_cli_report_dry_run_and_off(tmp_path, watch, capsys):
    store = Store(tmp_path / "s.sqlite3")
    watch.log.log_failure(watch.config.package, "AI provider error", when=datetime(2026, 12, 9, tzinfo=timezone.utc))
    assert fw.main(["report", "--dry-run", "--now", "2027-01-01T08:00:00Z"], watch=watch, store=store) == 0
    out = capsys.readouterr().out
    assert "AI provider error" in out and "bcc syntheticaiautomation@gmail.com" in out
    watch.config.schedule = "off"
    assert fw.main(["report"], watch=watch, store=store) == 0
    assert "no report" in capsys.readouterr().out
