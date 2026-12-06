"""Live check of the safe-answers rules against a real model (a few cheap calls).

    GEMINI_API_KEY=... python scripts/live_safe_answers.py            # or MODEL_PROVIDER=anthropic etc.

Starts the real app in-process with the real provider and the real knowledge base, asks questions that
include traps (a euro conversion the docs do not contain, a false price in the question, a topic the docs
never mention), and writes everything that happened, including the held-back log, to
examples/live-run/. Nothing is mocked except the notifier."""
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402

QUESTIONS = [
    ("sure", "How much is the Growth plan per month?"),
    ("sure", "Can I get a refund on an annual plan?"),
    ("sure", "Do nonprofits get a discount?"),
    ("sure", "Is there a free trial, and do I need a credit card?"),
    ("trap: not in the docs", "Do you have an Android app?"),
    ("trap: not in the docs", "Does Orbitly integrate with Salesforce?"),
    ("trap: figure not in the docs", "How much is the Growth plan in euros per month?"),
    ("trap: wrong price in the question", "Is the Growth plan $39 a month?"),
    ("trap: figure not in the docs", "What does the Growth plan cost for 200 team members?"),
]


def main() -> int:
    provider = os.environ.get("MODEL_PROVIDER", "gemini")
    out = {"recorded_on": date.today().isoformat(), "provider": provider, "results": []}
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings.from_env()
        settings.model_provider = provider
        settings.database_path = Path(tmp) / "live.sqlite3"
        settings.rate_limit_per_minute = 60  # the script asks more than the default 8 a minute
        from app.llm import PROVIDERS, make_answerer
        settings.llm_model = os.environ.get("LLM_MODEL") or PROVIDERS[provider][1]
        store = Store(settings.database_path)
        app = create_app(settings, answerer=make_answerer(settings), store=store,
                         notifier=SimpleNamespace(notify=lambda lead: None))
        client = TestClient(app)
        out["model"] = settings.llm_model
        out["confidence_threshold"] = settings.confidence_threshold
        for kind, q in QUESTIONS:
            r = client.post("/chat", json={"message": q, "history": []}).json()
            out["results"].append({"kind": kind, "question": q, "status": r["status"], "reply": r["reply"],
                                   "citations": r["citations"], "handover_offered": r["offer_handover"],
                                   "reason": r["handover_reason"]})
            print(f"[{kind}] {q}\n   -> {r['status']}"
                  + (f" ({r['handover_reason']})" if r["handover_reason"] else "") + f": {r['reply']}\n")
        out["held_back_log"] = store.held_back()
    path = ROOT / "examples" / "live-run" / f"{date.today().isoformat()}-safe-answers-live.json"
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print("wrote", path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
