---
title: "Gold Advisor — Gold buy-now-or-wait analysis with a staggered buy plan"
sidebar_label: "Gold Advisor"
description: "Gold buy-now-or-wait analysis with a staggered buy plan"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Gold Advisor

Gold buy-now-or-wait analysis with a staggered buy plan.

## Skill metadata

| | |
|---|---|
| Source | Optional — install with `hermes skills install official/finance/gold-advisor` |
| Path | `optional-skills/finance/gold-advisor` |
| Version | `0.1.0` |
| Author | Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `Gold`, `Finance`, `Investing`, `Commodities`, `India`, `Personal Finance` |
| Related skills | [`stocks`](/docs/user-guide/skills/optional/finance/finance-stocks) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# Gold Advisor Skill

Answers "should I buy gold now or wait for a dip?" for a specific amount,
goal and horizon. A stdlib script scores price signals (drawdown, RSI, trend);
the agent adds the macro regime from fresh news and returns a verdict plus a
tranche plan with dip triggers. It does not place orders, pick jewellers or
replace a licensed adviser.

## When to Use

- User asks whether to buy gold at today's price or wait
- User is saving in gold for a goal (children's education, wedding, retirement)
- User wants a lump-sum vs SIP / staggered plan for gold
- User asks which gold vehicle to use (ETF, bonds, coins, jewellery)
- A scheduled monthly gold check-in (see Procedure step 7)

## Prerequisites

Python 3.8+ stdlib only, no API key. Needs outbound HTTPS to
`query1.finance.yahoo.com` (unofficial endpoint, may rate-limit). If it is
blocked, pass `--from-file` with closes gathered another way.
Read `references/framework.md` before the first analysis — it holds the
macro rules, allocation bands and India-specific vehicle/tax notes.

## How to Run

Invoke through the `terminal` tool:

```
SCRIPT=~/.hermes/skills/finance/gold-advisor/scripts/gold_advisor.py
python3 $SCRIPT plan --amount 500000 --horizon 12 --currency INR --macro hawkish
```

Output is JSON: `usd` (indicators on COMEX gold), `local` (estimated price
per 10 g incl. duty, FX trend, duty-reversal risk), `score`, and `plan`.

## Quick Reference

```
python3 $SCRIPT snapshot                          # INR defaults, neutral macro
python3 $SCRIPT snapshot --currency USD
python3 $SCRIPT snapshot --macro dovish --duty 0.06
python3 $SCRIPT plan --amount 300000 --horizon 15 --months 6
python3 $SCRIPT plan --amount 5000 --horizon 8 --currency USD --macro neutral
python3 $SCRIPT snapshot --from-file closes.json  # {"gold_usd": [...], "fx": [...]}
```

Score (0-100): value 40 (drawdown from 2y high), momentum 20 (RSI14),
trend 20 (price vs 50/200-day SMA), macro 20 (agent-supplied).
`>=65 BUY_NOW` · `45-64 STAGGER` · `<45 WAIT_ACCUMULATE_SLOWLY`.
First tranche: 50% / 33% / 20%, plus 10 points when horizon >= 10 years.

## Procedure

1. **Pin the goal.** Ask (via `clarify` if missing): amount, horizon in years,
   country/currency, purpose (financial goal vs. future jewellery), and how
   much gold they already hold as % of savings. Do not guess the horizon.
2. **Technicals.** Run `snapshot` with `--macro neutral`. Note drawdown,
   RSI, trend and `local.duty_reversal_risk_pct`.
3. **Macro regime.** Use `web_search` for this week's: Fed path (hikes or
   cuts priced), US 10y real yield direction, dollar index, central-bank
   buying (World Gold Council), ETF flows, and latest bank targets (2-3 of
   Goldman, JPMorgan, UBS). Classify `hawkish` / `neutral` / `dovish` with the
   table in `references/framework.md`. Cite sources with dates.
4. **Local factors.** For India: verify the current import duty and pass
   `--duty`; check rupee trend and the domestic premium/discount. Other
   countries: pass their duty/VAT via `--duty` / `--gst`.
5. **Plan.** Run `plan` with the classified `--macro`, the user's amount and
   horizon. Check allocation against the bands in the framework; flag if
   gold would exceed them.
6. **Answer** in this order, concise:
   verdict (one line) → why (3-5 bullets: price vs peak, trend, macro,
   local factors) → plan table (tranche, amount, timing) → dip triggers in
   USD/oz and local/10 g → vehicle recommendation → key risks → sources.
   State it is analysis, not licensed financial advice.
7. **Optional recurring check.** Offer a monthly `cronjob` that re-runs
   steps 2-5 and reports whether a dip trigger fired.

## Pitfalls

- **Timing is not the goal.** For 10+ year goals, missing a bottom costs
  little; staying out of a rally costs more. Never recommend "wait" with no
  deployment schedule — always give dates and triggers.
- **Local price ≠ international price.** Indian prices carry import duty
  (15% since May 2026) and rupee moves. A duty cut (as in July 2024) drops
  domestic prices overnight — report `duty_reversal_risk_pct`.
- **Script price is an estimate.** Tell the user to check the IBJA rate or
  jeweller quote before buying; GST and making charges are extra.
- **Jewellery is consumption, not investment.** Making charges of 8-25%
  plus GST erase years of returns. For a future wedding need, accumulate in
  ETF/bonds and buy jewellery close to the date.
- **Horizon under 3 years.** Gold fell 30%+ peak-to-trough in 2026. Short
  money belongs in debt/FDs; the script adds a warning.
- **Stale numbers.** Bank targets, duties and tax rules change — always
  re-check with `web_search`; never quote them from memory.

## Verification

```
python3 ~/.hermes/skills/finance/gold-advisor/scripts/gold_advisor.py snapshot --currency USD
```

Returns JSON with numeric `usd.price`, `score.total` between 0 and 100, and
a `score.verdict`. On network failure it prints `{"error": ...}` and exits 1.
