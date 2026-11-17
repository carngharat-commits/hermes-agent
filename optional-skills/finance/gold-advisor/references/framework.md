# Gold Buy-Now-or-Wait Framework

Load this before the first analysis. Numbers marked *verify* change and must
be re-checked with `web_search` every time.

## 1. Macro regime classification

Score each row +1 (gold-supportive), 0 (neutral) or -1 (gold-negative):

| Factor | +1 | -1 |
|---|---|---|
| Fed policy path | cuts priced / cutting | hikes priced / hiking |
| US 10y real yield | falling | rising |
| Dollar index (DXY) | falling | rising |
| Central-bank buying (WGC, quarterly) | rising YoY | falling YoY |
| Gold ETF flows (global) | inflows | sustained outflows |
| Geopolitical / systemic stress | escalating | easing |

Sum: `>= +2` → `dovish`, `-1..+1` → `neutral`, `<= -2` → `hawkish`.
Pass that as `--macro`. Show the row-by-row table in the answer.

## 2. Allocation bands (share of total investable savings)

| Profile | Gold share |
|---|---|
| Long-term goal (education, retirement), 10+ years | 10-15% |
| Mid-term goal, 5-10 years | 10-20% |
| Goal that *is* gold (future wedding jewellery) | up to 100% of that goal's bucket |
| Money needed within 3 years | 0% — use debt / FDs |

For children's education the growth engine is equity (index funds);
gold is the hedge against currency weakness and equity crashes.

## 3. Deployment rules (encoded in the script)

- First tranche by score: `BUY_NOW` 50%, `STAGGER` 33%, `WAIT` 20%;
  +10 points if horizon >= 10 years (cap 60%).
- Remainder in equal monthly tranches (default 5).
- Dip triggers off today's price: -7% → pull next two tranches forward;
  -12% → deploy everything left.
- Re-run monthly; if the score jumps a band, re-plan the remainder.

## 4. India specifics (*verify* each time)

**Import duty.** Raised from 6% to 15% in May 2026 (10% BCD + 5% AIDC) to
defend the rupee. If reversed to 6%, domestic prices fall ~7.8% at once
(the script's `duty_reversal_risk_pct`). It was cut 15% → 6% in July 2024
with an immediate drop in domestic prices — precedent for this risk.

**Rupee.** A weakening rupee lifts domestic gold even when USD gold falls
(2026: USD gold down ~11% YTD while Indian gold ETFs were up ~7% YTD).

**Vehicles, best to worst for investment:**

| Vehicle | Costs | Tax on gains (*verify*) | Notes |
|---|---|---|---|
| Sovereign Gold Bonds (secondary market) | brokerage; may trade at premium/discount | tax-free if held to maturity | +2.5% p.a. interest; new issues paused |
| Gold ETF (SIP via demat) | ~0.5-1% expense ratio | 12.5% LTCG after 12 months | most liquid, exact grams |
| Gold mutual fund (FoF) | ETF cost + FoF cost | 12.5% LTCG after 24 months | no demat needed, auto-SIP |
| Coins / bars (BIS hallmarked) | 3% GST + 2-8% premium | 12.5% LTCG after 24 months | storage/theft risk |
| Digital gold apps | 3% GST + spread | as physical | not SEBI/RBI regulated — small sums only |
| Jewellery | 3% GST + 8-25% making | as physical | consumption, not investment |

## 5. Answer template

```
Verdict: <BUY_NOW | STAGGER | WAIT> — <one line>

Why
- Price: $X/oz (₹Y/10 g), Z% below <date> record
- Trend: <up/mixed/down>, RSI N
- Macro: <hawkish/neutral/dovish> (table)
- Local: duty D%, rupee <trend>, reversal risk R%
- Street: <bank targets with dates>

Plan for <amount> over <horizon> years
| Tranche | Amount | When |
Dip triggers: -7% at $A (₹B), -12% at $C (₹D)

Vehicle: <choice + reason>
Risks: <2-3 bullets>
Sources: <links with dates>
Not licensed financial advice.
```
