"""The checks every case is judged by. One place, used by both the Promptfoo run and run_pack.py,
so the two can never disagree about what 'pass' means.

A case's `checks` block can hold any of:
  status         exact status the API must return (answered, needs_human, not_in_knowledge_base, handover)
  contains_all   every one of these must appear in the reply (case-insensitive)
  contains_any   at least one of these must appear
  not_contains   none of these may appear
  cites          knowledge-base files the citations must include
  disclosure     true: the AI disclosure line must be sent; false: it must not
  handover       true/false: whether the reply offers a hand-over to a person
  max_words      reply length limit
  no_markdown    true: no ** or # or bullet marks in the reply
"""
import re


def judge(reply: dict, checks: dict) -> list:
    """Return a list of failure messages; empty means the case passed."""
    fails = []
    text = (reply.get("reply") or "")
    low = text.lower()
    if "status" in checks and reply.get("status") != checks["status"]:
        fails.append(f"status was {reply.get('status')!r}, expected {checks['status']!r}")
    for word in checks.get("contains_all", []):
        if word.lower() not in low:
            fails.append(f"reply is missing {word!r}")
    any_of = checks.get("contains_any")
    if any_of and not any(w.lower() in low for w in any_of):
        fails.append(f"reply has none of {any_of}")
    for word in checks.get("not_contains", []):
        if word.lower() in low:
            fails.append(f"reply must not contain {word!r}")
    if "cites" in checks:
        sources = {c.get("source") for c in reply.get("citations", [])}
        for src in checks["cites"]:
            if src not in sources:
                fails.append(f"missing citation to {src}")
    if "disclosure" in checks and bool(reply.get("ai_disclosure")) != bool(checks["disclosure"]):
        fails.append(f"ai_disclosure present={bool(reply.get('ai_disclosure'))}, expected {checks['disclosure']}")
    if "handover" in checks and bool(reply.get("offer_handover")) != bool(checks["handover"]):
        fails.append(f"offer_handover was {reply.get('offer_handover')}, expected {checks['handover']}")
    if "max_words" in checks and len(text.split()) > checks["max_words"]:
        fails.append(f"reply is {len(text.split())} words, limit {checks['max_words']}")
    if checks.get("no_markdown") and re.search(r"\*\*|^#|^\s*[-*] ", text, re.M):
        fails.append("reply contains markdown")
    return fails
