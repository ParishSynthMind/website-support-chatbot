"""Promptfoo assertion: judge the reply against the case's `checks` block (see checks.py)."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks import judge  # noqa: E402


def get_assert(output, context):
    fails = judge(json.loads(output), context["vars"]["checks"])
    return {"pass": not fails, "score": 0 if fails else 1, "reason": "; ".join(fails) or "all checks passed"}
