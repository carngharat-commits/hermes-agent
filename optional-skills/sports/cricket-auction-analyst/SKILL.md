---
name: cricket-auction-analyst
description: Rank cricket players and set auction bids from stats.
version: 1.0.0
author: carngharat-commits, Hermes Agent
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [Cricket, Auction, Sports, Stats, League]
    category: sports
    related_skills: []
---

# Cricket Auction Analyst Skill

Turns a league's past-season player stats (batting, bowling, fielding) into
an auction board: impact ratings, tiers and an open / target / max price for
every player, then gives live BID / STOP calls while the auction runs. Built
for local and society leagues (e.g. Evergreen Heights Season 7). It does not
scrape stats or know players outside the data you supply.

## When to Use

- A player auction is coming up and the user has previous seasons' stats.
- User asks "who should we buy", "what is X worth", "how much should I bid".
- During the auction: the user calls out a player and the current bid.
- After a sale: record it so prices re-balance for the money left.

## Prerequisites

Python 3.9+ stdlib only. Stats as CSV, XLSX (any number of sheets) or a
SQLite `.db`; one table per season or a `Season` column. Column names are
matched loosely (CricHeroes-style exports work as-is) — see
`references/methodology.md` for accepted columns. CricHeroes leaderboard
PDFs are converted with `scripts/cricheroes_pdf_to_csv.py`, which needs
`pdftotext` (poppler-utils) or `pypdf`.

Working files live in one folder, e.g. `~/evergreen-auction/`:
`data/` (stats), `config.json` (from `templates/auction_config.json`),
`pool.csv` (today's auction list, from `templates/auction_pool.csv`),
optional `history.csv` (past auction prices: Year, Team, Player, Price) and
`state.json` (sales, created automatically).

## How to Run

Run every command through the `terminal` tool:

```
A=~/.hermes/skills/sports/cricket-auction-analyst/scripts/auction_analyzer.py
W=~/evergreen-auction
FLAGS="--data $W/data --config $W/config.json --pool $W/pool.csv --state $W/state.json --history $W/history.csv"
python3 $A rank $FLAGS
```

Inside a profile the skill lives under that profile's `skills/` folder
instead (`~/.hermes/profiles/<name>/skills/...`). Add `--json` to any command
for machine-readable output.

To run this as a dedicated agent, create a profile and give it the auction
persona from `references/agent-prompt.md` as its `SOUL.md`:

```
hermes profile create auction
hermes -p auction skills install official/sports/cricket-auction-analyst
cp ~/.hermes/profiles/auction/skills/sports/cricket-auction-analyst/references/agent-prompt.md ~/.hermes/profiles/auction/SOUL.md
auction chat
```

## Quick Reference

```
python3 ${A%/*}/cricheroes_pdf_to_csv.py $W/data *.pdf  # CricHeroes PDFs -> CSV (dupes skipped)
python3 $A inspect --data $W/data                      # how files/columns/seasons were read
python3 $A rank $FLAGS [--top 20] [--role Bowler] [--csv $W/board.csv]
python3 $A player "Rahul Sharma" $FLAGS                # season-by-season card
python3 $A compare "A" "B" "C" $FLAGS
python3 $A advise "Rahul" --bid 1200 $FLAGS            # live verdict + walk-away price
python3 $A sold "Rahul Sharma" 1500 --team "Tower B" $FLAGS   # ambiguous names are refused
python3 $A sold "Vivaan Iyer" 2000 --team "Tower A" --retained --config $W/config.json --state $W/state.json
python3 $A undo --state $W/state.json
python3 $A status $FLAGS                               # purses, my needs, best left
```

## Procedure

1. **Collect auction rules once** — teams, purse per team, players to buy
   per team (`squad_size`; leave out an owner who plays), base
   price, bid increment, the user's team name, retained players and their
   cost, category rules (marquee sets, different base prices). Write them to
   `config.json`; per-player base prices/categories go in `pool.csv`. If the
   list uses full names ("Ketav Sagar Bhonsle"), map each stats name to it in
   `aliases` so the board, sales and history all use the list's names.
2. **Check the data** — convert PDFs first if needed, then `inspect`. Confirm every table got a season and the
   right kind (batting/bowling/fielding). Merge spellings listed under
   "Possible duplicate names" via `aliases` in the config. Re-run until clean.
3. **Record retentions** with `sold ... --retained` before ranking.
4. **Learn from past auctions** — if the user has old price sheets, convert
   them to `history.csv` (map nicknames to stats names using each team's
   roster) and compare price paid with that season's impact: it exposes the
   league's overpriced names and underpriced all-rounders, and the user's own
   repeat mistakes. `rank`/`advise` then show "last sold" next to each price.
5. **Build the board** — `rank` (write `--csv` for the user). Present: top
   targets per role, value picks (rising, Tier C/D at low prices), risks
   (declining, low availability, small sample), and a purse plan
   (e.g. one Tier A + three Tier B + base-price fillers). The computed
   walk-away prices are per player and ignore that the user must still fill
   the squad, so write the plan's stop prices to `my_limits` (and an overall
   `my_max_per_player`); `advise` then uses them and shows the stats figure
   alongside.
6. **Live auction** — for each player called: `advise NAME --bid N`, reply in
   two or three lines (verdict, walk-away, one reason). After the hammer:
   `sold NAME PRICE --team T`. Every sale re-prices the rest for the money
   and slots left, so always use fresh output.
7. **Between sets** — `status` for rival purses, max possible bids and the
   user's remaining role needs.

## Pitfalls

- Unrated players ("NO DATA") are priced at base; only bid more on the
  user's own scouting knowledge, and say so.
- Two files for the same season and stat type are **added together** —
  `inspect` warns; remove duplicates rather than ignore it.
- Fuzzy name matching ("K. Nair" → "Kabir Nair") is reported as a warning;
  confirm it with the user before relying on that price. A short name that
  fits several list players ("Rahul") is refused; ask which one.
- A season with only one sheet (e.g. bowling but no batting) is used for
  that part only; `rank` notes it. Ask for the missing sheet.
- Seasons labelled differently ("2024" vs "Season 6") need `season_weights`
  in the config; the highest weight marks the most recent season.
- Placeholder settings are used when `--config` is missing — prices are then
  illustrative only. Never present them as real numbers.
- Impact numbers ignore things stats can't see (captaincy, left-arm angle,
  fitness, recent form outside the league). Ask, don't assume.

## Verification

- `inspect` lists every expected season and shows no unmapped stat column.
- `rank` notes contain no "placeholder" line and no unconfirmed name match.
- Spot-check one known star with `player NAME` against the raw sheet.
- After a `sold`, `status` shows the purse and squad count change.
