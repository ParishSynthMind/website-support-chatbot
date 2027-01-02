"""Monthly tuning: the unanswered-question log, the daily digest and the owner's approve step.
Offline. Every test that approves something works on a COPY of the knowledge base in a temp folder."""
import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest

from app import digest as dg
from app.digest import ApprovalError, approve, dismiss, group_entries, open_groups, propose, read_decisions, render_digest
from app.kb import KnowledgeBase
from app.llm import AnswerResult
from app.unanswered import UnansweredLog, clean_page, mask, read_entries
from tests.conftest import ROOT

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
GROWTH = "How much is the Growth plan per month?"


def ask(client, message, page="", history=None):
    return client.post("/chat", json={"message": message, "history": history or [], "page": page}).json()


def logged(client):
    return read_entries(client.app.state.unanswered.path)


def entry(question, reason="not_in_knowledge_base", page="/help", when=NOW):
    return {"ts": when.isoformat(timespec="seconds"), "question": question, "reason": reason, "page": page}


@pytest.fixture
def kb_copy(tmp_path):
    dest = tmp_path / "kb"
    shutil.copytree(ROOT / "knowledge_base", dest)
    return dest


def snapshot(folder):
    return {p.name: p.read_bytes() for p in sorted(folder.iterdir())}


# ---- step 1: a log line for every way the bot can decline ----

def test_visitor_asking_for_a_person_is_logged(client):
    ask(client, "Can I talk to a human please?", page="/contact")
    [row] = logged(client)
    assert row["reason"] == "visitor_asked_for_person" and row["page"] == "/contact"


def test_question_the_docs_never_mention_is_logged(client):
    ask(client, "What's the weather in Paris?")
    assert [r["reason"] for r in logged(client)] == ["not_in_knowledge_base"]


def test_spend_cap_is_logged(make_client):
    c = make_client(monthly_spend_cap_usd=0.0)
    assert ask(c, GROWTH)["status"] == "unavailable"
    assert [r["reason"] for r in logged(c)] == ["spend_cap"]


def test_daily_cap_is_logged(client):
    client.store.allow_model_call = lambda: False
    assert ask(client, GROWTH)["status"] == "unavailable"
    assert [r["reason"] for r in logged(client)] == ["daily_cap"]


def test_model_error_is_logged(client):
    client.answerer.error = RuntimeError("provider down")
    assert ask(client, GROWTH)["status"] == "unavailable"
    assert [r["reason"] for r in logged(client)] == ["model_error"]


def test_below_the_confidence_threshold_is_logged(make_client):
    c = make_client(confidence_threshold=0.9)
    assert ask(c, "How much is the Growth plan per month, and does it work with Salesforce?")["status"] == "held_back"
    assert [r["reason"] for r in logged(c)] == ["low_confidence"]


def test_sources_that_disagree_are_logged(make_client, tmp_path):
    kb = tmp_path / "kb2"
    kb.mkdir()
    (kb / "old.md").write_text("# Old\n\n## Storage add-on\nExtra storage costs $10/month per 50GB.\n")
    (kb / "new.md").write_text("# New\n\n## Storage add-on\nExtra storage costs $12/month per 50GB.\n")
    c = make_client(knowledge_base_dir=kb)
    c.answerer.next = AnswerResult("answered", "Extra storage costs $10 a month per 50GB.", [1, 2], 10, 10)
    assert ask(c, "How much is extra storage?")["status"] == "held_back"
    assert [r["reason"] for r in logged(c)] == ["source_conflict"]


def test_an_unverified_figure_is_logged(client):
    client.answerer.next = AnswerResult("answered", "The Growth plan is $59 a month.", [1], 10, 10)
    assert ask(client, GROWTH)["status"] == "held_back"
    assert [r["reason"] for r in logged(client)] == ["unverified_figure"]


def test_the_model_asking_for_a_person_is_logged(client):
    client.answerer.next = AnswerResult("needs_human", "Let me get someone for that.", [], 10, 10)
    ask(client, GROWTH)
    assert [r["reason"] for r in logged(client)] == ["needs_human"]


def test_the_model_saying_i_dont_have_that_is_logged(client):
    client.answerer.next = AnswerResult("not_in_knowledge_base", "I don't have that.", [], 10, 10)
    ask(client, "Do you have an Android app for the integrations?")
    assert [r["reason"] for r in logged(client)] == ["not_in_knowledge_base"]


def test_an_answer_with_no_checkable_source_is_logged(client):
    client.answerer.next = AnswerResult("answered", "Sure, it is cheap.", [], 10, 10)
    assert ask(client, GROWTH)["status"] == "not_in_knowledge_base"
    assert [r["reason"] for r in logged(client)] == ["no_checkable_source"]


def test_a_confident_answer_logs_nothing(client):
    assert ask(client, GROWTH)["status"] == "answered"
    assert logged(client) == []


def test_each_line_has_time_question_reason_and_page(client):
    ask(client, "What's the weather in Paris?", page="https://shop.example.com/pricing?token=abc123#top")
    [row] = logged(client)
    assert set(row) == {"ts", "question", "reason", "page"}
    assert row["page"] == "/pricing"  # path only: no domain, query string or fragment
    assert datetime.fromisoformat(row["ts"])
    assert row["question"] == "What's the weather in Paris?"


def test_a_log_that_cannot_be_written_never_breaks_the_chat(client, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    client.app.state.unanswered.path = blocker / "sub" / "unanswered.jsonl"  # parent is a file: mkdir fails
    assert ask(client, "What's the weather in Paris?")["status"] == "not_in_knowledge_base"


def test_the_log_lives_in_the_data_folder_next_to_the_database(client, tmp_path):
    ask(client, "What's the weather in Paris?")
    assert client.app.state.unanswered.path == tmp_path / "unanswered.jsonl"


# ---- step 1: masking ----

@pytest.mark.parametrize("text, gone", [
    ("my email is sam.jones+work@example.co.uk, can you help", "sam.jones+work@example.co.uk"),
    ("Email me at SAM@Example.COM about billing", "SAM@Example.COM"),
    ("call me on +971 50 123 4567 about billing", "+971 50 123 4567"),
    ("my number is (020) 7946-0958", "(020) 7946-0958"),
    ("ring 555.123.4567 please", "555.123.4567"),
    ("phone 07911123456 thanks", "07911123456"),
    ("my card 4111111111111111 was charged twice", "4111111111111111"),
    ("my name is Sam Jones and I was charged twice", "Sam Jones"),
    ("Hi, I'm Priya, how do I cancel?", "Priya"),
    ("this is Dr. Okafor, do you have an API?", "Okafor"),
    ("Ask for Mrs Patel-Smith about the refund", "Patel-Smith"),
    ("How do I cancel? Thanks, Alex", "Alex"),
])
def test_personal_details_are_masked(text, gone):
    out = mask(text)
    assert gone not in out
    assert any(tag in out for tag in ("[email]", "[phone]", "[number]", "[name]"))


@pytest.mark.parametrize("text", [
    "How much is the Growth plan, is it $1,290 a year or $129 a month?",
    "Can I pay on 2027-03-05 instead?",
    "Does it include 50GB and 20 team members at 17% off?",
    "I'm interested in the Growth plan",
    "Is the free trial 14 days from 5 March 2027?",
])
def test_ordinary_questions_are_left_alone(text):
    assert mask(text) == text


def test_the_stored_log_line_never_holds_the_raw_details(client):
    ask(client, "my name is Sam Jones, email sam@example.com, phone +44 7911 123456: why was I charged twice on Android?")
    raw = client.app.state.unanswered.path.read_text()
    for secret in ("sam@example.com", "7911 123456", "Sam Jones"):
        assert secret not in raw
    [row] = logged(client)
    assert "[email]" in row["question"] and "[phone]" in row["question"] and "[name]" in row["question"]


def test_the_page_is_masked_and_stripped_of_the_query_too():
    assert clean_page("/account/sam@example.com/help?x=1") == "/account/[email]/help"
    assert clean_page("") == ""


# ---- step 2: the digest groups duplicates, counts them and proposes from the docs ----

def test_the_digest_groups_the_same_question_asked_in_different_words():
    entries = [
        entry("Do you have an Android app?", when=NOW - timedelta(hours=30)),
        entry("is there an android app"),
        entry("Android app available?", page="/pricing"),
        entry("Do you offer a student discount?"),
    ]
    groups = group_entries(entries)
    assert sorted(len(g.entries) for g in groups) == [1, 3]
    android = next(g for g in groups if len(g.entries) == 3)
    assert android.question == "Do you have an Android app?"  # the first time it was asked names the group


def test_group_ids_do_not_change_when_more_questions_join(kb_copy):
    first = group_entries([entry("Do you have an Android app?")])[0].gid
    later = group_entries([entry("Do you have an Android app?"), entry("android app?", when=NOW + timedelta(days=1))])[0].gid
    assert first == later


def test_the_digest_shows_counts_reasons_pages_and_new_asks(kb_copy):
    entries = [entry("Do you have an Android app?", "not_in_knowledge_base", "/help", NOW - timedelta(days=3)),
               entry("is there an android app", "low_confidence", "/pricing", NOW - timedelta(minutes=5)),
               entry("Android app available?", "not_in_knowledge_base", "/help", NOW - timedelta(minutes=1))]
    text = render_digest(open_groups(entries, []), KnowledgeBase.from_dir(kb_copy), "Orbitly", NOW)
    assert "asked 3 time(s), 2 new in the last 24 hours" in text
    assert "not_in_knowledge_base x2, low_confidence x1" in text
    assert "/help (2), /pricing (1)" in text
    assert "1 open groups, 3 questions" in text and "2027-01-02" in text


def test_a_draft_quotes_the_exact_passage_from_the_clients_own_docs(kb_copy):
    kb = KnowledgeBase.from_dir(kb_copy)
    p = propose("What is the response time for Growth plan support?", kb)
    assert p.draft and p.source == "pricing.md"
    pricing = (kb_copy / "pricing.md").read_text()
    assert all(line in pricing for line in p.draft.splitlines())  # word for word
    assert "12-hour response time" in p.draft
    text = render_digest(open_groups([entry("What is the response time for Growth plan support?", "low_confidence")], []),
                         kb, "Orbitly", NOW)
    assert "Exact source passage: pricing.md" in text and "12-hour response time" in text


def test_no_passage_means_needs_owner_input(kb_copy):
    kb = KnowledgeBase.from_dir(kb_copy)
    assert propose("Do you have an Android app?", kb).draft is None
    text = render_digest(open_groups([entry("Do you have an Android app?")], []), kb, "Orbitly", NOW)
    assert "Proposed answer: NEEDS OWNER INPUT" in text


def test_a_word_the_docs_never_use_means_needs_owner_input(kb_copy):
    p = propose("Does Orbitly work with Salesforce, Zoho and HubSpot for refunds on Android?", KnowledgeBase.from_dir(kb_copy))
    assert p.draft is None and "never mention" in p.note and "android" in p.note


def test_a_section_that_only_partly_covers_the_question_is_not_proposed(tmp_path):
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "a.md").write_text("# A\n\n## Pricing\nPricing plans are billed monthly.\n")
    (kb / "b.md").write_text("# B\n\n## Refunds\nRefunds are paid within 14 days.\n")
    (kb / "c.md").write_text("# C\n\n## Support\nSupport is answered by email.\n")
    p = propose("pricing refunds support", KnowledgeBase.from_dir(kb))
    assert p.draft is None and "covers only" in p.note


def test_docs_that_disagree_are_left_to_the_owner(tmp_path):
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "old.md").write_text("# Old\n\n## Storage add-on\nExtra storage costs $10/month per 50GB.\n")
    (kb / "new.md").write_text("# New\n\n## Storage add-on\nExtra storage costs $12/month per 50GB.\n")
    p = propose("How much is extra storage?", KnowledgeBase.from_dir(kb))
    assert p.draft is None and "disagree" in p.note


def test_questions_that_are_not_gaps_are_counted_but_get_no_proposal(kb_copy):
    entries = [entry("Can I talk to a human please?", "visitor_asked_for_person"), entry("hello?", "spend_cap")]
    text = render_digest(open_groups(entries, []), KnowledgeBase.from_dir(kb_copy), "Orbitly", NOW)
    assert "2 question(s) where the visitor asked for a person" in text and "Proposed answer" not in text


def test_an_empty_log_gives_an_honest_digest(kb_copy):
    text = render_digest([], KnowledgeBase.from_dir(kb_copy), "Orbitly", NOW)
    assert "0 open groups" in text and dg.NOTHING_WAITING in text


# ---- step 2: approve, and nothing is added without it ----

def write_log(tmp_path, entries):
    path = tmp_path / "unanswered.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return path, tmp_path / "unanswered-decisions.jsonl"


def test_approving_a_drafted_group_adds_it_to_the_knowledge_base_and_resolves_it(tmp_path, kb_copy):
    q = "What is the response time for Growth plan support?"
    log, decisions = write_log(tmp_path, [entry(q, "low_confidence"), entry("growth plan support response time?")])
    gid = group_entries(read_entries(log))[0].gid
    written = approve(gid, log, kb_copy, decisions, now=NOW)
    assert written == kb_copy / "approved-answers.md"
    text = written.read_text()
    assert f"## {q}" in text and "12-hour response time" in text and gid in text
    [d] = read_decisions(decisions)
    assert d["action"] == "approved" and d["group"] == gid
    assert open_groups(read_entries(log), read_decisions(decisions)) == []  # resolved


def test_approving_with_the_owners_own_wording_uses_that_wording(tmp_path, kb_copy):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?")])
    gid = group_entries(read_entries(log))[0].gid
    approve(gid, log, kb_copy, decisions, answer="Not yet. An Android app is planned for later in 2027.",
            question="Is there an Android app?", now=NOW)
    text = (kb_copy / "approved-answers.md").read_text()
    assert "## Is there an Android app?\nNot yet. An Android app is planned for later in 2027." in text


def test_the_running_bot_uses_an_approved_answer_without_a_restart(make_client, tmp_path, kb_copy):
    c = make_client(knowledge_base_dir=kb_copy)
    q = "Do you sell gift vouchers?"
    assert ask(c, q, page="/pricing")["status"] == "not_in_knowledge_base"
    assert c.answerer.calls == []  # before: nothing in the docs, no model call
    log = c.app.state.unanswered.path
    decisions = tmp_path / "unanswered-decisions.jsonl"
    gid = open_groups(read_entries(log), [])[0].gid
    approve(gid, log, kb_copy, decisions, answer="Yes, gift vouchers come in $25, $50 and $100 amounts.")
    c.answerer.next = AnswerResult("answered", "Yes, gift vouchers come in $25, $50 and $100 amounts.", [1], 10, 10)
    body = ask(c, q)
    assert body["status"] == "answered" and body["citations"][0]["source"] == "approved-answers.md"
    assert len(c.answerer.calls) == 1


def test_nothing_is_added_without_approval_digest_dismiss_and_the_logging_itself(tmp_path, kb_copy, capsys):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?"),
                                          entry("What is the response time for Growth plan support?", "low_confidence")])
    before = snapshot(kb_copy)
    assert dg.main(["--log", str(log), "--kb-dir", str(kb_copy), "digest", "--no-save"]) == 0
    assert "NEEDS OWNER INPUT" in capsys.readouterr().out
    assert snapshot(kb_copy) == before
    gid = group_entries(read_entries(log))[0].gid
    dismiss(gid, log, decisions, "spam", now=NOW)
    assert snapshot(kb_copy) == before and read_decisions(decisions)[0]["action"] == "dismissed"


def test_a_visitor_chatting_never_changes_the_knowledge_base(make_client, kb_copy):
    before = snapshot(kb_copy)
    c = make_client(knowledge_base_dir=kb_copy)
    for q in ("What's the weather in Paris?", "Can I talk to a human please?", "Do you offer a student discount?"):
        ask(c, q)
    assert len(logged(c)) == 3 and snapshot(kb_copy) == before


def test_a_group_with_no_draft_cannot_be_approved_without_an_answer(tmp_path, kb_copy):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?")])
    gid = group_entries(read_entries(log))[0].gid
    before = snapshot(kb_copy)
    with pytest.raises(ApprovalError, match="no draft answer"):
        approve(gid, log, kb_copy, decisions)
    assert snapshot(kb_copy) == before and not decisions.exists()


@pytest.mark.parametrize("answer", ["", "   ", "Yes.\n## A new heading\nSneaky", "x" * 2001])
def test_bad_answers_are_refused_and_change_nothing(tmp_path, kb_copy, answer):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?")])
    gid = group_entries(read_entries(log))[0].gid
    before = snapshot(kb_copy)
    with pytest.raises(ApprovalError):
        approve(gid, log, kb_copy, decisions, answer=answer)
    assert snapshot(kb_copy) == before and not decisions.exists()


def test_an_unknown_or_already_resolved_group_is_refused(tmp_path, kb_copy):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?")])
    gid = group_entries(read_entries(log))[0].gid
    with pytest.raises(ApprovalError, match="No open group"):
        approve("g-deadbeef", log, kb_copy, decisions, answer="x")
    approve(gid, log, kb_copy, decisions, answer="Not yet.", now=NOW)
    once = snapshot(kb_copy)
    with pytest.raises(ApprovalError, match="No open group"):
        approve(gid, log, kb_copy, decisions, answer="Not yet.")
    assert snapshot(kb_copy) == once  # the second attempt added nothing


def test_an_approved_question_that_is_asked_again_comes_back_but_a_dismissed_one_does_not(tmp_path, kb_copy):
    log, decisions = write_log(tmp_path, [entry("Do you have an Android app?", when=NOW - timedelta(days=2)),
                                          entry("Do you offer a student discount?", when=NOW - timedelta(days=2))])
    a, s = (g.gid for g in group_entries(read_entries(log)))
    approve(a, log, kb_copy, decisions, answer="Not yet.", now=NOW - timedelta(days=1))
    dismiss(s, log, decisions, now=NOW - timedelta(days=1))
    assert open_groups(read_entries(log), read_decisions(decisions)) == []
    with log.open("a") as f:
        f.write(json.dumps(entry("android app?", when=NOW)) + "\n")
        f.write(json.dumps(entry("student discount?", when=NOW)) + "\n")
    [back] = open_groups(read_entries(log), read_decisions(decisions))
    assert back.gid == a and len(back.entries) == 1


def test_the_command_line_approves_a_group_end_to_end(tmp_path, kb_copy, capsys):
    log, _ = write_log(tmp_path, [entry("Do you have an Android app?", when=NOW - timedelta(days=2))])
    gid = group_entries(read_entries(log))[0].gid
    base = ["--log", str(log), "--kb-dir", str(kb_copy)]
    assert dg.main(base + ["approve", gid]) == 2  # no draft and no --answer
    assert "Not done" in capsys.readouterr().err and not (kb_copy / "approved-answers.md").exists()
    assert dg.main(base + ["approve", gid, "--answer", "Not yet."]) == 0
    assert "Not yet." in (kb_copy / "approved-answers.md").read_text()
    assert dg.main(base + ["digest", "--no-save"]) == 0
    assert "Nothing waiting" in capsys.readouterr().out


def test_the_digest_is_saved_next_to_the_log(tmp_path, kb_copy):
    log, _ = write_log(tmp_path, [entry("Do you have an Android app?")])
    assert dg.main(["--log", str(log), "--kb-dir", str(kb_copy), "digest"]) == 0
    [saved] = list((tmp_path / "digests").glob("digest-*.md"))
    assert "Do you have an Android app?" in saved.read_text()


def test_the_log_class_appends_one_line_per_question(tmp_path):
    log = UnansweredLog(tmp_path / "d" / "u.jsonl", clock=lambda: NOW)
    assert log.record("one?", "low_confidence", "/a") and log.record("two?", "spend_cap")
    assert [(r["question"], r["ts"]) for r in log.entries()] == [("one?", "2027-01-02T12:00:00+00:00"),
                                                                 ("two?", "2027-01-02T12:00:00+00:00")]


def test_a_short_question_reappearing_inside_a_longer_one_is_the_same_group():
    groups = group_entries([entry("Do you have an Android app?"), entry("Android app available? my email is [email]")])
    assert len(groups) == 1 and len(groups[0].entries) == 2


def test_the_drafted_passage_is_only_the_lines_about_the_question_not_the_title_or_neighbours(kb_copy):
    p = propose("What is the response time for Growth plan support?", KnowledgeBase.from_dir(kb_copy))
    assert p.draft == "- Priority email support (12-hour response time)"
