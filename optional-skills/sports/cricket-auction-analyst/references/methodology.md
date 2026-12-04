# Methodology and Data Format

## Accepted data
- **Files:** `.csv`/`.tsv`, `.xlsx` (every sheet is read), SQLite `.db`
  (every table is read). Pass files or folders to `--data`. CricHeroes PDFs:
  convert first with `scripts/cricheroes_pdf_to_csv.py`. It needs
  `pdftotext` (poppler) or `pypdf`.
- **Season:** a `Season`/`Year` column, or a year / "Season N" / "S6" in the
  file or sheet name. Mixed labels ("2024" and "Season 6"): set
  `season_weights` in the config. The highest weight is treated as the most
  recent season.
- **Columns** are matched case- and punctuation-insensitively. The table type
  (batting / bowling / fielding / combined) is detected from its columns, so
  ambiguous headers resolve correctly. In a bowling sheet, `Runs` means runs
  conceded and `Inns` means bowling innings. In a combined sheet, the first
  `Runs` is batting and the second is bowling.

| Field | Example headers |
|---|---|
| player | Player, Player Name, Name, Batsman, Bowler |
| matches | Mat, Matches, M (M after O in an O-M-R-W table means maidens) |
| batting | Inns, Runs, Balls/BF, N/O, 4s, 6s, Avg, SR |
| bowling | Overs (3.4 = 3 overs 4 balls), Runs/Runs Conceded, Wkts, Econ, Avg, SR, Maidens, Dots |
| fielding | Catches/Ct, Stumpings/St, Run Outs/RO |
| info | Team, Role, Batting Hand, Bowling Style |

Missing counts are rebuilt from rates where possible:
balls = runs × 100 / SR; runs conceded = economy × overs, or average × wickets.
If there is no matches column, matches are taken from innings, otherwise from
the number of rows (match-by-match data). Such rows are flagged "matches estimated".

## Impact per match
For each player-season, with league pars computed from that season's data:

- **Batting** = runs + `sr_weight` × (runs − balls × par SR / 100)
- **Bowling** = wickets × wicket value + (par runs-per-ball × balls bowled − runs conceded)
  - wicket value = 0.75 × league runs-per-wicket, clamped to 8–30 runs
    (override with `scoring.wicket_value`)
- **Fielding** = catches × 8 + stumpings × 10 + run-outs × 10

Rate = total / matches. Seasons are combined with recency weights (default
newest-first 0.5 / 0.3 / 0.2), and each season also counts in proportion to
matches played. Each component is combined only over the seasons whose data
covers it, so a bowling-only season updates bowling form without zeroing
batting. Trend uses only the components the latest season has, and absence
from the latest season is flagged only when that season is complete.

**Small samples:** the rate is shrunk toward the league's 35th-percentile
player using `shrink_matches` (default 3) phantom matches. **Availability:**
each player's matches ÷ the most matches anyone on *their team* played that
season, so a team knocked out early does not count as players being absent.
Final impact = shrunk rate × (0.7 + 0.3 × availability).

**Role:** taken from a role column (or the pool file) when present. Otherwise:
stumpings → Wicketkeeper; more than 65% of positive value from bowling → Bowler;
30–65% from bowling with a regular bowling workload (or at least 45%) →
All-rounder; anything else → Batter. "Regular workload" is relative to the
league's busiest bowlers, so it works for T5 and T20 alike.

**Flags:** rising / declining when the latest season differs by 20% or more
from earlier seasons (scaled to the league median); inconsistent; small
sample (fewer than 4 matches); low availability (under 50%); did not play the
latest season.

## Prices
Value over replacement (VORP) auction pricing over the players still unsold:

1. Slots left = teams × squad size − players sold. The top-ranked players who
   fill those slots are "draftable". The replacement level is the first
   player outside them.
2. Spare money = money left in the room − base price for every slot,
   × `spend_ratio` (0.95).
3. Fair price = base + spare money × VORP^`convexity` ÷ Σ VORP^`convexity`
   (convexity 1.25: stars cost disproportionately more, as in real rooms).
4. Bands: **open** = 0.75 × fair; **target** = fair; **max** = fair × 1.2
   (Tier A) / 1.15 (B) / 1.1 (C–D). Everything is capped at one team's purse
   minus base price for its other slots, and rounded to the bid increment.
5. Tiers by rank: A = top `teams` players, B = next 2 × teams,
   C = next 4 × teams, D = the rest.

After every `sold`, the same calculation runs again with the money and slots
left. If rivals overspend early, the remaining prices fall. If they hold back,
prices rise.

**History (`--history`):** past prices are shown as "last sold" in `rank`,
`player` and `advise`. Stats prices are what a player is *worth*. Comparing
them with last year's price shows where the room over- or under-pays.

**Live `advise`:** walk-away = max × role adjustment (×1.08 if your squad is
still short of that role, ×0.85 if the role is covered), plus up to +7% if
two or fewer Tier A/B players of that role remain. The total adjustment is
capped at ×1.12 and never exceeds your hard cap (purse left − (slots left −
1) × base). Your own plan overrides it: a price in `my_limits` replaces the
walk-away for that player, and `my_max_per_player` caps everyone else. Both
stay under the hard cap, and the output shows the stats walk-away beside them.
