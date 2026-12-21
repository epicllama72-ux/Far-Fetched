# Builder snapshot, 21 December 2026

A frozen copy of the nightly builder as it ran before the budget upgrade
(main at commit 2782473). Nothing here is run by any workflow.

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

    git checkout 2782473 -- scripts/make_daily.py scripts/make_stock.py .github/workflows/daily.yml .github/workflows/stock.yml

Typical cost of this version: $1.30 to $2.50 a night.
