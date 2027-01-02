"""Unanswered-question log: the raw material for the monthly tuning review.

Every time the bot cannot answer (declines, is below the confidence threshold, says "I don't
have that", or hands the visitor to a person) one line is appended to a local JSONL file:
time, the visitor's question with personal details masked, why it could not answer, and the
page the visitor was on. The file stays on the server's own disk (the `data/` folder, which
git ignores). Nothing here sends anything anywhere, and nothing here calls a model.

The masking is done before the line is written, so the unmasked text is never stored in the log.
"""
import json
import logging
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlsplit

log = logging.getLogger("support_chatbot")

MAX_FILE_BYTES = 5_000_000  # a flood of questions stops being recorded rather than filling the disk

# Reasons that are about the bot or the visitor's wish, not about a gap in the help docs. They are
# still logged (the owner should see them), but the digest does not propose an answer for them.
NOT_A_KNOWLEDGE_GAP = ("visitor_asked_for_person", "spend_cap", "daily_cap", "model_error")

EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
# 7 to 15 digits, allowing + ( ) . - and spaces between them: +971 50 123 4567, (020) 7946-0958, 555.123.4567
PHONE = re.compile(r"(?<![\w$£€])\+?\(?\d[\d\s().\-]{5,}\d(?![\w%])")
LONG_NUMBER = re.compile(r"\b\d{12,19}\b")  # card numbers and the like, even without separators
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# "my name is Sam Jones", "I'm Sam", "this is Sam Jones", "call me Sam", "name: Sam", "regards, Sam"
_NAME = r"[A-Z][a-zA-Z'\u2019\-]+(?:\s+[A-Z][a-zA-Z'\u2019\-]+){0,2}"
NAME_INTRO = re.compile(
    r"(?i:\b(?:my name is|my name's|name is|name:|i am|i'm|im|this is|call me|name's)\s+)(" + _NAME + r")")
NAME_SIGNOFF = re.compile(r"(?i:\b(?:regards|thanks|thank you|cheers|sincerely|best),?\s+)(" + _NAME + r")\s*[.!]?\s*$")
NAME_TITLE = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof)\.?\s+(" + _NAME + r")")
# Words that follow "I'm" or "this is" without being a name ("I'm Interested", "This is Urgent").
_NOT_NAMES = {
    "interested", "looking", "trying", "wondering", "having", "getting", "unable", "not", "sorry", "happy", "new",
    "using", "on", "in", "at", "the", "a", "an", "also", "still", "just", "urgent", "important", "about", "from",
    "here", "there", "confused", "curious", "stuck", "locked", "mr", "mrs", "ms", "miss", "dr", "prof"}

PLACEHOLDER = re.compile(r"\[(?:email|phone|name|number)\]")


def _phone_sub(m: "re.Match") -> str:
    text = m.group(0)
    digits = sum(c.isdigit() for c in text)
    if digits < 7 or digits > 15 or ISO_DATE.match(text.strip()):
        return text
    return "[phone]"


def _name_sub(m: "re.Match") -> str:
    first = m.group(1).split()[0].lower()
    if first in _NOT_NAMES:
        return m.group(0)
    return m.group(0)[: m.start(1) - m.start(0)] + "[name]"


def mask(text: str) -> str:
    """Hide emails, phone numbers, long digit strings and names the visitor introduced themselves with.

    Emails, phone numbers and card-style numbers are found by pattern and are reliable. Names in free
    text cannot be found reliably by any simple rule: this catches "my name is ...", "I'm ...", "this
    is ...", "call me ...", "Mr/Ms/Dr ..." and a sign-off name, and misses a name that is just dropped
    into a sentence. The owner reads the digest with that in mind (README, Monthly tuning)."""
    text = EMAIL.sub("[email]", text or "")
    text = LONG_NUMBER.sub("[number]", text)
    text = PHONE.sub(_phone_sub, text)
    text = NAME_TITLE.sub(lambda m: m.group(0)[: m.start(1) - m.start(0)] + "[name]", text)
    text = NAME_INTRO.sub(_name_sub, text)
    text = NAME_SIGNOFF.sub(_name_sub, text)
    return text


def clean_page(page: Optional[str]) -> str:
    """Just the path of the page the visitor was on: no domain, no query string, no fragment, because
    those can hold tokens or personal details. Masked as well, and capped in length."""
    page = (page or "").strip()
    if not page:
        return ""
    path = urlsplit(page).path if "://" in page or page.startswith("/") else page.split("?")[0].split("#")[0]
    return mask(path)[:200]


class UnansweredLog:
    """Append-only JSONL file, one line per question the bot could not answer."""

    def __init__(self, path: Path, clock=None):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def record(self, question: str, reason: str, page: Optional[str] = None) -> bool:
        """Write one line. Never raises: a full disk or a bad path must not break a chat. Returns True
        if the line was written, and logs the failure (it is not silent) if not."""
        line = {"ts": self._clock().isoformat(timespec="seconds"),
                "question": mask(question).strip()[:500], "reason": reason, "page": clean_page(page)}
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > MAX_FILE_BYTES:
                    log.warning("Unanswered log %s is over %d bytes; not recording more.", self.path, MAX_FILE_BYTES)
                    return False
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(line, ensure_ascii=False) + "\n")
            return True
        except OSError:
            log.exception("Could not write the unanswered-question log")
            return False

    def entries(self) -> List[dict]:
        return read_entries(self.path)


def read_entries(path: Path) -> List[dict]:
    path = Path(path)
    if not path.exists():
        return []
    out = []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            log.warning("Skipping unreadable line %d in %s", n, path)
            continue
        if isinstance(row, dict) and row.get("question") and row.get("ts"):
            out.append(row)
    return out
