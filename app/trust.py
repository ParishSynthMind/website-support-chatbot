"""Safe answers: two checks that run on every model reply before it reaches the visitor.

1. Confidence rule. The reply is sent only if it is grounded: the sections it cites must
   cover enough of what the visitor asked (CONFIDENCE_THRESHOLD, 0 to 1), and the cited
   sections must not disagree with each other about a price or percentage.
2. Figure checker. Every price, percentage, number and month named in the reply must also
   appear in the cited source text. A figure that is not in the sources blocks the reply.

Anything that fails goes to a person instead. The checks are plain Python, with no model
call, so they cost nothing and behave the same whichever AI provider is switched on.

Limits, stated plainly: figures written as words ("fourteen days") are not read, and a
number that is in the cited section but belongs to a different fact still passes. The
checker catches invented and wrong figures, not every possible misreading.
"""
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

from .kb import Hit, tokenize

MONEY = re.compile(r"(?:[$£€]|\b(?:USD|GBP|EUR|AED)\s?)\s?(\d[\d,]*(?:\.\d+)?)", re.IGNORECASE)
PERCENT = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s?(?:%|percent\b|per cent\b)", re.IGNORECASE)
NUMBER = re.compile(r"(?<![\w.])(\d[\d,]*(?:\.\d+)?)")
MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august",
          "september", "october", "november", "december")
_MON = r"(" + "|".join(MONTHS) + r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b\.?"
# a month counts as a date only next to a day or year: "March 5", "5th March", "March 2027"
MONTH = re.compile(r"\b" + _MON + r"\s*\d|\d(?:st|nd|rd|th)?\s+" + _MON, re.IGNORECASE)
_MONTH_FULL = {m[:3]: m for m in MONTHS}

Figure = Tuple[str, str]  # (kind, value): ("money", "49"), ("percent", "17"), ("number", "14"), ("month", "march")


def _norm(num: str) -> str:
    num = num.replace(",", "")
    if "." in num:
        num = num.rstrip("0").rstrip(".")
    return num.lstrip("0") or "0"


def extract_figures(text: str) -> Set[Figure]:
    """Every price, percentage, plain number and month-with-a-day in `text`, normalised."""
    out: Set[Figure] = set()
    covered = []
    for kind, pattern in (("money", MONEY), ("percent", PERCENT)):
        for m in pattern.finditer(text):
            out.add((kind, _norm(m.group(1))))
            covered.append(m.span(1))
    for m in NUMBER.finditer(text):
        # The same digits were already counted as a price or percentage; they are also kept as a
        # plain number so a source that writes "49 USD" or "49GB" still matches a reply's "49".
        out.add(("number", _norm(m.group(1))))
    for m in MONTH.finditer(text):
        name = (m.group(1) or m.group(2)).lower()[:3]
        out.add(("month", _MONTH_FULL.get(name, name)))
    return out


def unsupported_figures(reply: str, sources: Sequence[str]) -> List[str]:
    """Figures named in `reply` that the source text does not contain, as readable strings.
    A price must match a price and a percentage a percentage; a plain number may match any number."""
    source_figs: Set[Figure] = set()
    for s in sources:
        source_figs |= extract_figures(s)
    source_numbers = {v for k, v in source_figs if k == "number"}
    reply_figs = extract_figures(reply)
    typed = {v for k, v in reply_figs if k in ("money", "percent")}
    missing = []
    for kind, value in sorted(reply_figs):
        if kind == "number":
            if value in typed:  # already judged as a price or percentage
                continue
            ok = value in source_numbers
        else:
            ok = (kind, value) in source_figs
        if not ok:
            missing.append({"money": f"${value}", "percent": f"{value}%"}.get(kind, value))
    return missing


# Everyday question verbs that say nothing about the topic, so they never count for or against.
FILLER = {"use", "work", "happen", "start", "long", "need", "want", "know", "tell", "like", "make",
          "give", "show", "take", "see", "look", "find", "try", "mean"}
UNKNOWN_WEIGHT = 0.25  # a word that appears nowhere in the knowledge base counts a quarter as much as the rarest known word


def _same_word(a: str, b: str) -> bool:
    """Equal, or one is the start of the other once both are 5+ letters (cancel / cancellation)."""
    return a == b or (min(len(a), len(b)) >= 5 and (a.startswith(b) or b.startswith(a)))


def confidence(question: str, cited: Sequence[Hit], idf: Optional[Dict[str, float]] = None) -> float:
    """How much of what the visitor asked about the cited sections cover, from 0 to 1.
    Each content word counts by how rare it is in the knowledge base (`idf`, from the retriever), so
    missing "chargeback" matters far more than missing "happens". Words that are nowhere in the
    knowledge base still count, at a quarter weight, so a question about something the docs never
    mention scores low. 1.0 means every word asked about is in the sources the answer relied on."""
    idf = idf or {}
    top = max(idf.values(), default=1.0)
    terms = {t for t in tokenize(question) if t not in FILLER}
    if not terms:
        return 1.0
    have: Set[str] = set()
    for h in cited:
        have.update(tokenize(h.chunk.text))
    total = got = 0.0
    for t in terms:
        w = idf.get(t, top * UNKNOWN_WEIGHT)
        total += w
        if any(_same_word(t, h) for h in have):
            got += w
    return got / total if total else 1.0


_LEAD = re.compile(r"^[\s#>*\-]+")


def conflicts(cited: Sequence[Hit]) -> List[str]:
    """Different cited sections that give the same labelled item (the words before a price or
    percentage on a line) a different value. Returns a readable description per conflict."""
    seen = {}  # label -> {value: chunk id}
    for idx, h in enumerate(cited):
        for line in h.chunk.text.splitlines():
            line = _LEAD.sub("", line)
            for pattern, sym in ((MONEY, "$"), (PERCENT, "%")):
                m = pattern.search(line)
                if not m:
                    continue
                label = " ".join(sorted(set(tokenize(line[: m.start()]))))
                if not label:
                    continue
                value = _norm(m.group(1))
                seen.setdefault((label, sym), {}).setdefault(value, set()).add(idx)
    found = []
    for (label, sym), values in seen.items():
        if len(values) > 1 and len({i for ids in values.values() for i in ids}) > 1:
            shown = " vs ".join(f"{sym}{v}" if sym == "$" else f"{v}%" for v in sorted(values))
            found.append(f"{label}: {shown}")
    return found


@dataclass
class Verdict:
    ok: bool
    reason: str = ""  # "", "low_confidence", "source_conflict" or "unverified_figure"
    score: float = 1.0
    detail: List[str] = field(default_factory=list)


def check_reply(question: str, reply: str, cited: Sequence[Hit], threshold: float,
                idf: Optional[Dict[str, float]] = None) -> Verdict:
    """Run the three checks in order of cost. `cited` are the sections the answer relied on."""
    score = confidence(question, cited, idf)
    if score < threshold:
        return Verdict(False, "low_confidence", score, [f"confidence {score:.2f} below {threshold:.2f}"])
    clash = conflicts(cited)
    if clash:
        return Verdict(False, "source_conflict", score, clash)
    bad = unsupported_figures(reply, [h.chunk.text for h in cited])
    if bad:
        return Verdict(False, "unverified_figure", score, bad)
    return Verdict(True, "", score)
