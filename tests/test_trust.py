"""Safe answers: the confidence rule and the figure checker. Offline, no key, no network.
The checks are plain Python, so these tests exercise the real code, not a mock of it."""
import pytest

from app.kb import Chunk, Hit, KnowledgeBase
from app.llm import AnswerResult
from app.main import DONT_KNOW, HELD_BACK
from app.trust import check_reply, confidence, conflicts, extract_figures, unsupported_figures

PRICING = ("Growth plan - $49 per month (or $490/year)\n- Up to 20 team members\n- 50GB file storage\n"
           "Annual billing saves approximately 17% (two months free). 14-day free trial from 5 March 2027.")


def hit(text, source="pricing.md", heading="Growth"):
    return Hit(Chunk(source, heading, text), 1.0)


def ask(client, message, history=None):
    return client.post("/chat", json={"message": message, "history": history or []}).json()


# ---- figure checker: matching, mismatching, invented ----

def test_figures_that_are_in_the_source_pass():
    reply = "Growth is $49 a month or $490 a year, 20 team members, 17% off annually, with a 14-day trial."
    assert unsupported_figures(reply, [PRICING]) == []


def test_a_figure_that_differs_from_the_source_is_caught():
    assert unsupported_figures("The Growth plan is $59 a month.", [PRICING]) == ["$59"]


def test_an_invented_figure_is_caught_even_when_the_rest_is_right():
    bad = unsupported_figures("Growth is $49 a month and includes 100GB of storage.", [PRICING])
    assert bad == ["100"]


def test_a_price_must_match_a_price_and_a_percentage_a_percentage():
    # 50 is in the source as 50GB, not as a price or a percentage
    assert unsupported_figures("It costs $50 a month.", [PRICING]) == ["$50"]
    assert unsupported_figures("You save 49%.", [PRICING]) == ["49%"]
    assert unsupported_figures("You get 50GB.", [PRICING]) == []


def test_thousands_separators_and_trailing_zeros_do_not_cause_false_alarms():
    assert unsupported_figures("$1290 a year", ["Scale - $1,290/year"]) == []
    assert unsupported_figures("$49.00 a month", ["$49/month"]) == []
    assert unsupported_figures("$1,290 a year", ["Scale - $129/month"]) == ["$1290"]


def test_dates_are_checked_including_the_month():
    assert unsupported_figures("Starts on 5 March 2027.", [PRICING]) == []
    assert unsupported_figures("Starts on 6 March 2027.", [PRICING]) == ["6"]
    assert unsupported_figures("Starts on 5 April 2027.", [PRICING]) == ["april"]
    assert ("month", "nov") not in extract_figures("It may be fine")  # "may" the verb is not a date


def test_a_reply_with_no_figures_has_nothing_to_check():
    assert unsupported_figures("Yes, you can cancel any time from Billing Settings.", [PRICING]) == []


def test_figures_are_only_checked_against_the_sections_the_answer_cites():
    assert check_reply("growth plan price", "Growth is $49 a month.", [hit("Scale - $129/month", heading="Scale")],
                       0.0).reason == "unverified_figure"


# ---- confidence rule ----

def test_confidence_is_high_when_the_cited_section_covers_the_question():
    assert confidence("How much is the Growth plan per month?", [hit(PRICING)]) == 1.0


def test_confidence_is_low_when_the_cited_section_is_about_something_else():
    assert confidence("Does Orbitly integrate with Salesforce?", [hit(PRICING)]) < 0.3


def test_rare_words_count_more_than_filler_words():
    kb = KnowledgeBase([Chunk("a.md", "A", "chargeback leads to suspension"), Chunk("b.md", "B", "plans cost money")])
    with_idf = confidence("What happens if I start a chargeback?", [Hit(kb.chunks[0], 1)], kb.idf)
    assert with_idf == 1.0  # "happens" and "start" are filler


def test_a_word_the_docs_never_mention_drags_confidence_down():
    kb = KnowledgeBase([Chunk("a.md", "Webhooks", "webhooks are on the Growth plan"), Chunk("b.md", "B", "other stuff here")])
    full = confidence("webhooks", [Hit(kb.chunks[0], 1)], kb.idf)
    partial = confidence("webhooks salesforce", [Hit(kb.chunks[0], 1)], kb.idf)
    assert full == 1.0 and partial < full


# ---- conflict between sources ----

def test_two_cited_sections_that_disagree_on_a_price_are_a_conflict():
    a = hit("Extra storage: $10/month per 50GB", "old.md", "Add-ons")
    b = hit("Extra storage: $12/month per 50GB", "new.md", "Add-ons")
    assert conflicts([a, b]) == ["extra storage: $10 vs $12"]
    assert check_reply("extra storage price", "Extra storage is $10 a month.", [a, b], 0.0).reason == "source_conflict"


def test_sections_that_agree_or_describe_different_things_are_not_a_conflict():
    a = hit("Starter - $19/month", "pricing.md", "Starter")
    b = hit("Growth - $49/month", "pricing.md", "Growth")
    c = hit("Extra storage: $10/month", "other.md", "Add-ons")
    d = hit("Extra storage: $10/month", "third.md", "Add-ons")
    assert conflicts([a, b]) == [] and conflicts([c, d]) == []


# ---- through the API ----

def test_confident_question_is_answered(client):
    body = ask(client, "How much is the Growth plan per month?")
    assert body["status"] == "answered" and body["reply"] == "The Growth plan is $49 a month."
    assert body["offer_handover"] is False and client.store.held_back() == []


def test_unknown_question_is_handed_over_with_a_clear_message(client):
    client.answerer.next = AnswerResult("not_in_knowledge_base", "I don't have that.", [], 10, 10)
    body = ask(client, "Do you have an Android app for the integrations?")
    assert body["status"] == "not_in_knowledge_base" and body["offer_handover"] is True
    assert body["handover_reason"] == "not_in_knowledge_base"


def test_question_the_docs_never_mention_skips_the_model_and_is_handed_over(client):
    body = ask(client, "What's the weather in Paris?")
    assert body["reply"] == DONT_KNOW and body["offer_handover"] is True and client.answerer.calls == []


def test_invented_figure_is_blocked_logged_and_handed_over(client):
    client.answerer.next = AnswerResult("answered", "The Growth plan is $59 a month.", [1], 1000, 100)
    q = "How much is the Growth plan per month?"
    body = ask(client, q)
    assert body["status"] == "held_back" and body["reply"] == HELD_BACK
    assert "$59" not in body["reply"] and body["citations"] == []
    assert body["offer_handover"] is True and body["handover_reason"] == "unverified_figure"
    [row] = client.store.held_back()
    assert row["question"] == q and row["reason"] == "unverified_figure"
    assert row["detail"] == ["$59"] and row["blocked_reply"] == "The Growth plan is $59 a month."


def test_model_citing_the_wrong_section_for_its_figure_is_blocked(client):
    hits = client.answerer.__class__  # noqa: F841 (the fake re-points citations only for the default id 1)
    client.answerer.next = AnswerResult("answered", "The Growth plan is $49 a month.", [1, 1], 10, 10)
    body = ask(client, "How much is the Growth plan per month?")
    # first retrieved section is the add-ons list, which has no $49
    assert body["status"] == "held_back" and body["handover_reason"] == "unverified_figure"


def test_the_blocked_text_never_reaches_the_visitor_in_any_field(client):
    client.answerer.next = AnswerResult("answered", "Growth is $49 a month and includes 100GB of storage.", [1], 10, 10)
    body = ask(client, "How much is the Growth plan per month?")
    assert body["status"] == "held_back"
    assert "100GB" not in str(body) and "$49" not in str(body)


def test_borderline_confidence_follows_the_threshold(make_client):
    q = "How much is the Growth plan per month, and does it work with Salesforce?"
    low = make_client(confidence_threshold=0.0)
    assert ask(low, q)["status"] == "answered"  # rule switched off
    strict = make_client(confidence_threshold=0.9)
    body = ask(strict, q)
    assert body["status"] == "held_back" and body["handover_reason"] == "low_confidence"
    [row] = strict.store.held_back()
    assert row["reason"] == "low_confidence" and row["detail"][0].startswith("confidence ")
    mid = make_client()  # default threshold
    assert ask(mid, q)["status"] in ("answered", "held_back")


def test_default_threshold_hands_over_a_question_the_cited_section_does_not_cover(make_client):
    c = make_client()
    c.answerer.next = AnswerResult("answered", "Yes, we work with Salesforce.", [1], 10, 10)
    body = ask(c, "Does Orbitly work with Salesforce, Zoho, Pipedrive and HubSpot?")
    assert body["status"] in ("held_back", "not_in_knowledge_base") and body["offer_handover"] is True
    assert "Yes, we work with Salesforce" not in body["reply"]


def test_sources_that_disagree_are_handed_over(make_client, tmp_path):
    kb = tmp_path / "kb"
    kb.mkdir()
    (kb / "old.md").write_text("# Old\n\n## Storage add-on\nExtra storage costs $10/month per 50GB.\n")
    (kb / "new.md").write_text("# New\n\n## Storage add-on\nExtra storage costs $12/month per 50GB.\n")
    c = make_client(knowledge_base_dir=kb)
    c.answerer.next = AnswerResult("answered", "Extra storage costs $10 a month per 50GB.", [1, 2], 10, 10)
    body = ask(c, "How much is extra storage?")
    assert body["status"] == "held_back" and body["handover_reason"] == "source_conflict"
    assert c.store.held_back()[0]["detail"] == ["cost extra storage: $10 vs $12"]


def test_a_held_back_question_can_be_handed_to_a_person(client):
    client.answerer.next = AnswerResult("answered", "The Growth plan is $59 a month.", [1], 10, 10)
    q = "How much is the Growth plan per month?"
    body = ask(client, q)
    r = client.post("/handover", json={"name": "Sam", "email": "sam@example.com", "question": q,
                                       "reason": body["handover_reason"], "transcript": []})
    assert r.status_code == 200 and client.notifier.leads[0]["reason"] == "unverified_figure"


@pytest.mark.parametrize("threshold", [0.0, 0.5, 1.0])
def test_threshold_is_a_setting(make_client, threshold):
    assert make_client(confidence_threshold=threshold).settings.confidence_threshold == threshold


def test_threshold_comes_from_the_environment(monkeypatch):
    from app.config import Settings

    monkeypatch.setenv("CONFIDENCE_THRESHOLD", "0.7")
    assert Settings.from_env().confidence_threshold == 0.7
