"""Run the regression pack on one or two models WITHOUT Node, and print the result as a table plus a
one-line summary to paste on the Client Delivery Register card.

  python regression-pack/run_pack.py --old old-stub --new new-stub     # demo, no key, no cost
  python regression-pack/run_pack.py --old claude-sonnet-5-5 --new <replacement-id>   # real swap

Exit code 0 only if the NEW setup passes every ACCEPT case and is not worse than the old one on the rest.
(Promptfoo gives the same checks in a browser matrix: see README.)
"""
import argparse
import datetime
import json
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from checks import judge  # noqa: E402
from provider import ask  # noqa: E402


def run(model: str, cases: list) -> list:
    rows = []
    for c in cases:
        v = c["vars"]
        try:
            fails = judge(ask(model, v["message"], v["history"]), v["checks"])
        except Exception as e:  # a crash is a failure, never a skip
            fails = [f"crashed: {type(e).__name__}: {e}"]
        rows.append((c["description"], fails))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--json", help="also write full results here")
    a = ap.parse_args()
    cases = yaml.safe_load((HERE / "cases.yaml").read_text())
    old, new = run(a.old, cases), run(a.new, cases)
    print(f"{'case':52} {a.old:>10} {a.new:>10}")
    for (d, fo), (_, fn) in zip(old, new):
        print(f"{d[:52]:52} {'pass' if not fo else 'FAIL':>10} {'pass' if not fn else 'FAIL':>10}")
        for f in fn:
            print(f"      new: {f}")
    acc = [i for i, c in enumerate(cases) if c["description"].startswith("ACCEPT")]
    po, pn = sum(not f for _, f in old), sum(not f for _, f in new)
    acc_ok = all(not new[i][1] for i in acc)
    worse = [new[i][0] for i in range(len(cases)) if new[i][1] and not old[i][1]]
    ship = acc_ok and not worse
    print(f"\nRESULT: {'SAFE TO SWAP' if ship else 'DO NOT SWAP'}")
    print(f"Register line: {datetime.date.today()} | old {a.old} {po}/{len(cases)} | new {a.new} {pn}/{len(cases)} | "
          f"accept cases {'all pass' if acc_ok else 'FAILED'} | newly failing: {len(worse)} | {'ship' if ship else 'blocked'}")
    if a.json:
        Path(a.json).write_text(json.dumps({"old": old, "new": new}, indent=1))
    return 0 if ship else 1


if __name__ == "__main__":
    raise SystemExit(main())
