# Regression pack: run this before any model, prompt or tool change

Before the support chatbot is moved to a different AI model (a vendor retires the old one, a price changes, a
faster one appears), or its prompt is edited, this pack is run on the **old** and the **new** setup side by side.
The change ships only if the new setup passes every acceptance case and is not worse on the rest.

- `cases.yaml`: 26 cases. The 5 `ACCEPT:` cases are the acceptance tests agreed with the client; the rest are
  realistic extra questions (prices, refunds, integrations, a prompt-injection attempt, an out-of-scope request,
  gibberish, a follow-up turn). Each case lists *checks*, not exact wording: the right status, the right fact in
  the reply, the right source cited, the AI disclosure present on the first turn, handover offered when it
  should be, length limit, no markdown. Add a case for every real fault found after delivery.
- `checks.py`: what "pass" means, in one place. Used by both runners below.
- `provider.py`: runs the real `/chat` code of this app for a named model.
- `stubs.py`: two local stand-ins (`old-stub`, a deliberately worse `new-stub`) so the machinery can be proved
  with no API key and no cost.

## Run it

Plain Python, no Node needed (also what CI runs, see `tests/test_regression_pack.py`):

    python regression-pack/run_pack.py --old old-stub --new new-stub
    python regression-pack/run_pack.py --old claude-sonnet-5-5 --new <replacement model id>   # real swap, needs the key

It prints a table, `SAFE TO SWAP` or `DO NOT SWAP`, and one `Register line` to paste on the client's card.

With [Promptfoo](https://www.promptfoo.dev) (open-source eval tool; gives a side-by-side matrix in a browser):

    cd regression-pack
    npx promptfoo@latest eval -c promptfooconfig.yaml
    npx promptfoo@latest view

Edit the two `model:` lines in `promptfooconfig.yaml` for a real swap.

## What was proven, honestly

Run on 6 Dec 2026 with the two local stubs, no API key, no spend: the accepted setup passed 26 of 26; the worse
setup passed 17 of 26 and failed 2 of the 5 acceptance cases (it refunded a person's own charge itself, padded
and marked-down the prices, and stopped citing the integrations page). Promptfoo and `run_pack.py` agreed on
every case. **Not run:** a real model against a real replacement; that needs the client's own key.
