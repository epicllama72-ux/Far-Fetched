# Builder snapshot, 21 December 2026

A frozen copy of the nightly builder before the budget upgrade, plus the
fake-writer fix added the same day (see below). Nothing here is run by any
workflow.

| File here | Live file it was copied from |
|---|---|
| make_daily.py | scripts/make_daily.py |
| make_stock.py | scripts/make_stock.py |
| editor_feedback.json | data/editor_feedback.json |
| daily.yml.txt | .github/workflows/daily.yml |
| stock.yml.txt | .github/workflows/stock.yml |

## To go back to this builder

Copy each file over its live counterpart (dropping the `.txt` from the two
workflow files) and merge. Or, with git:

    cp scripts/snapshots/2026-12-21/make_daily.py scripts/make_daily.py

## What is in this version

Everything as it ran up to 21 December 2026, plus the fake-writer fix:

- fakes are modelled on true stories that ran in the game, with one
  inconsistency built in, and written in two short batches;
- every new fake is checked for game fit and for a correct, fatal tell;
- an answer cut off at the length limit is retried once with less thinking
  instead of being paid for four times.

The builder exactly as it was before that fix (the version that cost $1.30
to $2.50 a night) is at commit 2782473:

    git checkout 2782473 -- scripts/make_daily.py
