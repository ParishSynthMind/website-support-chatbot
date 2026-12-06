"""The regression pack must itself stay healthy: the accepted setup passes every case, and a worse
'new model' is caught. (Playbook rule B25.) Runs offline with the two local stubs."""
import sys
from pathlib import Path

import yaml

PACK = Path(__file__).resolve().parent.parent / "regression-pack"
sys.path.insert(0, str(PACK))

import run_pack  # noqa: E402

CASES = yaml.safe_load((PACK / "cases.yaml").read_text())


def test_pack_has_the_agreed_size_and_the_five_acceptance_cases():
    assert 20 <= len(CASES) <= 50
    assert sum(c["description"].startswith("ACCEPT") for c in CASES) == 5


def test_accepted_setup_passes_every_case():
    assert all(not fails for _, fails in run_pack.run("old-stub", CASES))


def test_a_worse_model_is_caught_and_the_swap_is_blocked():
    rows = dict(run_pack.run("new-stub", CASES))
    assert rows["ACCEPT: own duplicate charge goes to a person"]  # failures listed
    assert sum(bool(f) for f in rows.values()) >= 5
