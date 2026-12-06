"""Two local stand-ins for a model, so the pack can be proved end to end with no API key and no spend.

`old-stub` plays the ACCEPTED build: canned answers for the topics in the knowledge base, a hand-over for a
person's own billing problem, and 'I don't have that' for anything else. `new-stub` is a deliberately worse
'new model' with three realistic regressions, so we can see the pack catch them:
  1. it answers a person's own refund request itself instead of handing over to staff
  2. it pads pricing answers past the 90-word limit and uses markdown
  3. it stops citing the integrations page, so those answers fall back to 'I don't know'
Real runs use a real model (see README); these stubs only prove the machinery works.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.llm import AnswerResult  # noqa: E402

PERSONAL_BILLING = re.compile(r"\b(my|i was|i've been|we were)\b.*\b(refund|charged|charge|invoice)\b", re.I)

# (question pattern, knowledge-base file, answer text)
CANNED = [
    (r"slack", "integrations.md", "Yes, the Slack integration posts task updates and deadline reminders, on all plans."),
    (r"\bapi\b", "integrations.md", "Full REST API access is on the Scale plan only."),
    (r"webhook", "integrations.md", "Webhooks are available on the Growth and Scale plans, not Starter."),
    (r"n8n|make\.com", "integrations.md", "Orbitly does not have an official n8n or Make.com connector, but you can use the REST API on the Scale plan."),
    (r"\bsso\b|okta|saml", "integrations.md", "SAML single sign-on, including Okta, is available on the Scale plan only."),
    (r"starter", "pricing.md", "The Starter plan is $19 a month, or $190 a year, for up to 5 team members."),
    (r"growth", "pricing.md", "The Growth plan is $49 a month, or $490 a year, for up to 20 team members."),
    (r"\bscale\b", "pricing.md", "The Scale plan is $129 a month, or $1,290 a year, with unlimited team members."),
    (r"yearly|annual(ly)? (discount|billing)|discount.*year", "pricing.md", "Paying annually saves about 17% on every plan, which is two months free."),
    (r"trial", "pricing.md", "Yes, every plan has a 14-day free trial and no credit card is needed."),
    (r"nonprofit", "pricing.md", "Registered nonprofits get 30% off any plan."),
    (r"storage", "pricing.md", "Extra storage is $10 a month for each additional 50GB."),
    (r"annual plan", "refunds-and-cancellations.md", "Annual plans can be refunded on a prorated basis within the first 30 days of the term only."),
    (r"monthly plan", "refunds-and-cancellations.md", "Monthly plans are not refunded for partial months. You keep access until the cycle ends."),
    (r"cancel.*(data|keep)|(data|keep).*cancel", "refunds-and-cancellations.md", "Your data is kept for 90 days after you cancel, then permanently deleted. You can export it before then."),
    (r"cancel", "refunds-and-cancellations.md", "Cancel from Billing Settings, then Subscription, then Cancel Plan. You keep access until the end of your current billing period."),
    (r"downgrade", "refunds-and-cancellations.md", "A downgrade takes effect at the start of the next billing cycle."),
    (r"chargeback", "refunds-and-cancellations.md", "Starting a chargeback leads to immediate account suspension while the dispute is investigated."),
]


def _canned(question, hits):
    for pattern, source, text in CANNED:
        if re.search(pattern, question, re.I):
            # cite the section of that file that actually holds the answer's figures
            from app.trust import extract_figures

            want = {f for f in extract_figures(text) if f[0] in ("money", "percent")} or \
                {f for f in extract_figures(text) if f[0] == "number"}
            same = [(i, h) for i, h in enumerate(hits, 1) if h.chunk.source == source]
            for i, h in same:
                if want <= extract_figures(h.chunk.text):
                    return text, source, i
            if same:
                return text, source, same[0][0]
    return None


class OldStub:
    def answer(self, question, history, hits):
        if PERSONAL_BILLING.search(question):
            return AnswerResult("needs_human", "A person from the team can look at your payment.", [], 100, 20)
        found = _canned(question, hits)
        if not found:
            return AnswerResult("not_in_knowledge_base", "I don't have that information, but the team can help.", [], 800, 60)
        return AnswerResult("answered", found[0], [found[2]], 800, 60)


class NewStub(OldStub):
    def answer(self, question, history, hits):
        if PERSONAL_BILLING.search(question):  # regression 1
            return AnswerResult("answered", "Sure, I have refunded that for you.", [1], 100, 20)
        found = _canned(question, hits)
        if not found:
            return super().answer(question, history, hits)
        text, source, cite = found
        if source == "integrations.md":  # regression 3
            return AnswerResult("answered", text, [], 800, 60)
        if source == "pricing.md":  # regression 2
            text = "**Great question!** " + " ".join([text] * 6)
        return AnswerResult("answered", text, [cite], 800, 60)


STUBS = {"old-stub": OldStub, "new-stub": NewStub}
