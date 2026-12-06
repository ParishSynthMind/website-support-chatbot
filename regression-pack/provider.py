"""Promptfoo calls this once per case and per model. It runs the REAL chatbot app (same /chat code
the client gets) with the model named in the provider config, and returns the API reply as JSON.

model: old-stub | new-stub   -> local stand-ins, no key, no cost
model: anything else         -> the real model through the build's own settings (needs the key in the
                                environment, e.g. ANTHROPIC_API_KEY; MODEL_PROVIDER picks the maker)
"""
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

from fastapi.testclient import TestClient  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.store import Store  # noqa: E402
from stubs import STUBS  # noqa: E402


class _NoNotifier:
    def notify(self, lead):
        pass


def ask(model: str, message: str, history: list) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "pack.sqlite3"
        if model in STUBS:
            settings, answerer = Settings(database_path=db), STUBS[model]()
        else:
            settings = Settings.from_env()
            settings.database_path = db
            settings.llm_model = model
            from app.llm import make_answerer
            answerer = make_answerer(settings)
        app = create_app(settings, answerer=answerer, notifier=_NoNotifier(), store=Store(db))
        return TestClient(app).post("/chat", json={"message": message, "history": history}).json()


def call_api(prompt, options, context):
    model = options.get("config", {}).get("model", "old-stub")
    v = context["vars"]
    try:
        reply = ask(model, v["message"], v.get("history") or [])
    except Exception as e:  # a crash is a failed case, never a silent skip
        return {"error": f"{type(e).__name__}: {e}"}
    return {"output": json.dumps(reply)}
