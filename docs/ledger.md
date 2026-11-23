# Jev decisions ledger

`logs/decisions.jsonl` is append-only. Do not edit or delete rows.

## Required fields (2026-11-23)

On `costly_action_gate` and `needs_approval`, `caller` and `goal` are required. A missing or
`unknown` caller, or an empty goal, is rejected (exit 2) and the CLI prints
`required fields: caller, action, goal`.

`action` is also required, but the default `required_fields: soft` mode only warns when it is
missing (the call still runs). Several live bots omit it, including X Account Crew, Abathur, and
Creative Ops MGR. Set `required_fields: enforce` to reject those calls. `creative_qc` and
`handoff` are unchanged.

## What the cap counts

The cap sums actual `cost_cents` (Jev token usage priced by `cost.usd_per_mtok_*`) in the
configured window (default: calendar month ET). Estimates (`est_cost_cents` /
`budget_cents_cap`) are a pre-check against what is left and are never booked (Chris t3123s12587).

Every new row writes `committed_cents`: the amount that row counts toward the cap, which is the
actual `cost_cents` when present and `0` otherwise. Summing `committed_cents` on rows written
after 11/23 equals what the cap counted. Historical `committed_cents` from 11/16-11/17 were bot
estimates (5c or 50c) and are ignored by `spent_cents`.

### Why D:554 reported 8.9c left of $5 while November `cost_cents` sums to ~26.8c

At 11/17 12:46:30 PM ET, D:554 (`Loop`, estimate 50c) failed with
`cost_cap: estimate 50.00c over remaining 8.9490c (calendar_month_et)`. The cap was still 500c
(the $15 raise under t3122u had not been applied yet). The then-current formula added
`cost_cents` and the old estimate-style `committed_cents`:

- November `cost_cents` before D:554: 26.051040c
- November `committed_cents` before D:554: 465.0c (nine 50c rows and three 5c rows)
- Spent: 491.051040c
- Remaining: 500 - 491.051040 = 8.948960c, reported as 8.9490c

A November sum of `cost_cents` alone is about 26.8c (actual Jev usage). The 26.8c vs 8.9c-left
gap is that old estimate booking, not a missing ledger field. Since t3123s12587 the cap counts
actual `cost_cents` only.

## Caller aliases

On write, these names are stored as one canonical form. History is not rewritten; use
`src.callers.canonical_caller` as an additive view when grouping old rows.

- Engineer: `engineer`, `Grok Bot engineer`
- Motion Director: `motion-director`
- Grok Bot Video Studio: `grok-bot-video-studio`, `Studio`
- X Account Crew: `XAccountCrew`, `X Account Crew · X growth + content`, `X Crew`

`Engineer-test` / `engineer-test` stay distinct.

## Backfill tags

307 handoff rows written 11/20 1:02-1:03 PM ET (the Primo kickoff plus Abathur's BACKFILL / orig
rows; D:711 and D:714-1020, not the three live gates in the same minute) are tagged in
`config/backfill-tags.jsonl`. The ledger itself was not changed. Weekly counts should call
`src.backfill.iter_rows(path, skip_backfill=True)`.
