"""Daily digest of unanswered questions, and the owner's approve step.

    python -m app.digest digest                       # group, count, propose; prints and saves the digest
    python -m app.digest approve g-1a2b3c4d           # add the drafted answer to the knowledge base
    python -m app.digest approve g-1a2b3c4d --answer "Your own wording"
    python -m app.digest dismiss g-1a2b3c4d           # not a question for the bot; nothing is added

The digest only reads: the log (data/unanswered.jsonl) and the knowledge base. It never writes to
the knowledge base. The only code that does is `approve`, which the owner runs per group, and it
writes one section to knowledge_base/approved-answers.md and records the decision. No model is
called anywhere, so the digest costs nothing and nothing leaves the machine.
"""
import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Template
from typing import Dict, List, Optional, Sequence

from .config import ROOT
from .kb import Chunk, KnowledgeBase, tokenize
from .trust import FILLER, _same_word, confidence, conflicts, unsupported_figures
from .unanswered import NOT_A_KNOWLEDGE_GAP, PLACEHOLDER, read_entries

TEMPLATES = ROOT / "templates"
APPROVED_FILE = "approved-answers.md"
SIMILARITY = 0.6           # two questions with at least this share of content words in common are one group
DRAFT_THRESHOLD = 0.7      # the closest docs section must cover this share of the question to be proposed
NEEDS_OWNER = "NEEDS OWNER INPUT"
MAX_ANSWER_CHARS = 2000
NOTHING_WAITING = "Nothing waiting. The bot answered everything, or handed it over for a reason that is not a docs gap."


def _terms(question: str) -> frozenset:
    return frozenset(t for t in tokenize(PLACEHOLDER.sub(" ", question)) if t not in FILLER)


def _similar(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return a == b
    small, big = (a, b) if len(a) <= len(b) else (b, a)
    # mostly the same words, or a short question whose every word reappears inside a longer one
    return len(a & b) / len(a | b) >= SIMILARITY or (len(small) >= 2 and small <= big)


def group_id(question: str) -> str:
    key = "|".join(sorted(_terms(question))) or re.sub(r"\W+", " ", question.lower()).strip()
    return "g-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]


@dataclass
class Group:
    gid: str
    entries: List[dict] = field(default_factory=list)

    @property
    def question(self) -> str:  # the first time it was asked is the group's name, so the id never moves
        return self.entries[0]["question"]

    @property
    def gap(self) -> bool:
        return any(e.get("reason") not in NOT_A_KNOWLEDGE_GAP for e in self.entries)


def group_entries(entries: Sequence[dict]) -> List[Group]:
    """Cluster questions that ask the same thing in different words (content words after stemming,
    personal-detail placeholders ignored). Each question joins the first group it is similar to."""
    groups: List[Group] = []
    terms: List[frozenset] = []
    for e in sorted(entries, key=lambda e: e["ts"]):
        t = _terms(e["question"])
        for g, gt in zip(groups, terms):
            if _similar(t, gt):
                g.entries.append(e)
                break
        else:
            groups.append(Group(group_id(e["question"]), [e]))
            terms.append(t)
    return groups


# ---- the owner's decisions ----

def read_decisions(path: Path) -> List[dict]:
    path = Path(path)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def open_groups(entries: Sequence[dict], decisions: Sequence[dict]) -> List[Group]:
    """Groups still waiting for the owner. An approved group comes back if the same question is asked
    again after the approval (the answer did not work); a dismissed one stays dismissed."""
    last: Dict[str, dict] = {}
    for d in decisions:
        last[d["group"]] = d
    out = []
    for g in group_entries(entries):
        d = last.get(g.gid)
        if d is None:
            out.append(g)
        elif d["action"] == "approved":
            later = [e for e in g.entries if e["ts"] > d["ts"]]
            if later:
                out.append(Group(g.gid, later))
    return out


# ---- proposing an answer from the client's own knowledge base ----

@dataclass
class Proposal:
    draft: Optional[str]          # None means needs owner input
    source: str = ""
    heading: str = ""
    note: str = ""


def _passage(question: str, chunk: Chunk, idf: dict) -> str:
    """The lines of the section that talk about what was asked, copied exactly as written."""
    asked = _terms(question)
    lines = chunk.text.splitlines()
    if len(lines) > 1 and lines[1].lstrip().startswith("#"):
        lines = lines[1:]  # the document title that the knowledge base puts in front of every section
    body = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    scored = []
    for i, ln in enumerate(body):
        words = set(tokenize(ln))
        s = sum(idf.get(t, 0.0) for t in asked if any(_same_word(t, w) for w in words))
        if s > 0:
            scored.append((s, i))
    best = max((s for s, _ in scored), default=0.0)
    keep = sorted(i for s, i in sorted(scored, reverse=True)[:3] if s >= best * 0.5)
    return "\n".join(body[i] for i in keep) if keep else "\n".join(body[:3])


def propose(question: str, kb: KnowledgeBase, threshold: float = DRAFT_THRESHOLD) -> Proposal:
    hits = kb.search(question, 3)
    if not hits:
        return Proposal(None, note="Nothing in the knowledge base shares a word with this question.")
    top = hits[0]
    where = f"{top.chunk.source} > {top.chunk.heading}"
    clash = conflicts(hits)
    if clash:
        return Proposal(None, top.chunk.source, top.chunk.heading,
                        "The docs disagree with each other: " + "; ".join(clash) + ". The owner decides which is right.")
    vocabulary = list(kb.idf)
    unknown = sorted(t for t in _terms(question) if not any(_same_word(t, w) for w in vocabulary))
    if unknown:  # a word the docs never use: whatever section is closest, it cannot answer that part
        return Proposal(None, top.chunk.source, top.chunk.heading,
                        "Your docs never mention: " + ", ".join(unknown) + f". Closest section is {where}.")
    score = confidence(question, [top], kb.idf)
    if score < threshold:
        return Proposal(None, top.chunk.source, top.chunk.heading,
                        f"Closest section is {where}, but it covers only {score:.0%} of what was asked.")
    passage = _passage(question, top.chunk, kb.idf)
    if unsupported_figures(passage, [top.chunk.text]):  # cannot happen for a verbatim copy; kept as a guard
        return Proposal(None, top.chunk.source, top.chunk.heading, "Could not verify the figures in the passage.")
    return Proposal(passage, top.chunk.source, top.chunk.heading, f"Taken word for word from {where}.")


# ---- the digest ----

def _when(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _render(name: str, **values) -> str:
    return Template((TEMPLATES / name).read_text(encoding="utf-8")).substitute(**values)


def render_digest(groups: Sequence[Group], kb: KnowledgeBase, company: str, now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=24)
    gaps = sorted((g for g in groups if g.gap), key=lambda g: (-len(g.entries), g.gid))
    others = [g for g in groups if not g.gap]
    blocks = []
    for g in gaps:
        e = g.entries
        variants = sorted({x["question"] for x in e} - {g.question})[:3]
        reasons = ", ".join(f"{r} x{n}" for r, n in Counter(x.get("reason", "?") for x in e).most_common())
        pages = ", ".join(f"{p or '(unknown)'} ({n})" for p, n in Counter(x.get("page", "") for x in e).most_common(3))
        p = propose(g.question, kb)
        if p.draft:
            proposal = (f"Proposed answer (from your own docs): {p.draft}\n"
                        f"Exact source passage: {p.source} > {p.heading}\n{p.note}")
            actions = (f"Approve as written:      python -m app.digest approve {g.gid}\n"
                       f"Approve, your wording:   python -m app.digest approve {g.gid} --answer \"...\"\n"
                       f"Not for the bot:         python -m app.digest dismiss {g.gid}")
        else:
            proposal = f"Proposed answer: {NEEDS_OWNER}\n{p.note}"
            actions = (f"Approve with your answer: python -m app.digest approve {g.gid} --answer \"...\"\n"
                       f"Not for the bot:          python -m app.digest dismiss {g.gid}")
        blocks.append(_render(
            "digest-group.md.tmpl", gid=g.gid, count=len(e),
            new_count=sum(1 for x in e if _when(x["ts"]) >= cutoff), first=e[0]["ts"], last=e[-1]["ts"],
            question=g.question, variants=("\nAlso asked: " + "; ".join(f'"{v}"' for v in variants)) if variants else "",
            reasons=reasons, pages=pages, proposal=proposal, actions=actions))
    footer = ""
    if others:
        n = sum(len(g.entries) for g in others)
        footer = (f"Also logged, but not gaps in your docs: {n} question(s) where the visitor asked for a person "
                  f"or the assistant was unavailable (spend cap, daily cap or a model error). No answer is proposed for these.")
    return _render("digest.md.tmpl", company=company, date=now.strftime("%Y-%m-%d"),
                   open_groups=len(gaps), open_asks=sum(len(g.entries) for g in gaps),
                   new_asks=sum(1 for g in gaps for x in g.entries if _when(x["ts"]) >= cutoff),
                   footer=footer, groups="\n".join(blocks) if blocks else NOTHING_WAITING)


# ---- approve and dismiss: the only code that changes anything ----

class ApprovalError(Exception):
    pass


def _find(gid: str, entries, decisions) -> Group:
    for g in open_groups(entries, decisions):
        if g.gid == gid:
            return g
    raise ApprovalError(f"No open group {gid}. It may be resolved already, or the id is wrong (run the digest again).")


def _record(decisions_path: Path, now: datetime, gid: str, action: str, **extra) -> None:
    row = {"ts": now.isoformat(timespec="seconds"), "group": gid, "action": action, **extra}
    decisions_path = Path(decisions_path)
    decisions_path.parent.mkdir(parents=True, exist_ok=True)
    with decisions_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def approve(gid: str, log_path: Path, kb_dir: Path, decisions_path: Path, answer: Optional[str] = None,
            question: Optional[str] = None, now: Optional[datetime] = None) -> Path:
    """Add one answer to the knowledge base, with the owner's say-so, and mark the group resolved.
    With no `answer`, the draft from the client's own docs is used; if there is no draft the owner
    must supply one. Returns the knowledge-base file that was written."""
    now = now or datetime.now(timezone.utc)
    entries, decisions = read_entries(log_path), read_decisions(decisions_path)
    group = _find(gid, entries, decisions)
    if answer is None:
        p = propose(group.question, KnowledgeBase.from_dir(kb_dir))
        if not p.draft:
            raise ApprovalError(f"{gid} has no draft answer ({p.note}). Approve it with --answer \"your wording\".")
        answer = p.draft
    answer = answer.strip()
    if not answer:
        raise ApprovalError("The answer is empty.")
    if len(answer) > MAX_ANSWER_CHARS:
        raise ApprovalError(f"The answer is over {MAX_ANSWER_CHARS} characters; please shorten it.")
    if any(ln.lstrip().startswith("#") for ln in answer.splitlines()):
        raise ApprovalError("An answer cannot contain a line starting with '#': it would split the knowledge base section.")
    heading = " ".join((question or group.question).split())[:200]
    if not heading:
        raise ApprovalError("The question is empty.")
    kb_file = Path(kb_dir) / APPROVED_FILE
    prefix = "" if kb_file.exists() else "# Approved answers\n\nAnswers the owner approved from the unanswered-question digest.\n"
    with kb_file.open("a", encoding="utf-8") as f:
        f.write(f"{prefix}\n## {heading}\n{answer}\n\n<!-- approved {now.date().isoformat()}, group {gid} -->\n")
    _record(decisions_path, now, gid, "approved", question=heading, answer=answer, kb_file=kb_file.name)
    return kb_file


def dismiss(gid: str, log_path: Path, decisions_path: Path, note: str = "", now: Optional[datetime] = None) -> None:
    now = now or datetime.now(timezone.utc)
    _find(gid, read_entries(log_path), read_decisions(decisions_path))
    _record(decisions_path, now, gid, "dismissed", note=note)


# ---- command line ----

def main(argv: Optional[Sequence[str]] = None) -> int:
    from .config import Settings

    ap = argparse.ArgumentParser(prog="python -m app.digest", description=__doc__.split("\n\n")[0])
    ap.add_argument("--log", type=Path, help="unanswered log (default: UNANSWERED_PATH or data/unanswered.jsonl)")
    ap.add_argument("--kb-dir", type=Path, help="knowledge base folder (default: KNOWLEDGE_BASE_DIR)")
    ap.add_argument("--decisions", type=Path, help="decisions file (default: next to the log)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("digest", help="group, count and propose; read-only for the knowledge base")
    d.add_argument("--no-save", action="store_true", help="print only; do not save data/digests/digest-DATE.md")
    a = sub.add_parser("approve", help="add the answer for one group to the knowledge base")
    a.add_argument("group")
    a.add_argument("--answer", help="your own wording (required when the digest says NEEDS OWNER INPUT)")
    a.add_argument("--question", help="the question as it should appear in the knowledge base")
    x = sub.add_parser("dismiss", help="mark a group as not a question for the bot; adds nothing")
    x.add_argument("group")
    x.add_argument("--note", default="")
    args = ap.parse_args(argv)

    s = Settings.from_env()
    log_path = args.log or s.unanswered_path or Path(s.database_path).parent / "unanswered.jsonl"
    kb_dir = args.kb_dir or s.knowledge_base_dir
    decisions = args.decisions or Path(log_path).with_name("unanswered-decisions.jsonl")
    try:
        if args.cmd == "digest":
            kb = KnowledgeBase.from_dir(kb_dir)
            text = render_digest(open_groups(read_entries(log_path), read_decisions(decisions)), kb, s.company_name)
            print(text)
            if not args.no_save:
                out = Path(log_path).parent / "digests"
                out.mkdir(parents=True, exist_ok=True)
                target = out / f"digest-{datetime.now(timezone.utc):%Y-%m-%d}.md"
                target.write_text(text, encoding="utf-8")
                print(f"\nSaved to {target}", file=sys.stderr)
        elif args.cmd == "approve":
            f = approve(args.group, log_path, kb_dir, decisions, args.answer, args.question)
            print(f"Approved {args.group}: added to {f}. The running bot picks it up on its next question.")
        else:
            dismiss(args.group, log_path, decisions, args.note)
            print(f"Dismissed {args.group}. Nothing was added to the knowledge base.")
    except ApprovalError as e:
        print(f"Not done: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
