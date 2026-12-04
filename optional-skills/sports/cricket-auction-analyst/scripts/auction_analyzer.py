#!/usr/bin/env python3
"""Cricket auction analyzer.

Turns past-season player stats (CSV / XLSX / SQLite) into player rankings,
fair auction prices and live bid advice. Python stdlib only.

Commands (run with -h on any of them for options):
  inspect  --data PATH...                 check columns, seasons and name clashes
  rank     --data PATH... [--config ...]  full auction board with price bands
  player   NAME --data PATH...            season-by-season card for one player
  compare  NAME NAME... --data PATH...    side-by-side comparison
  advise   NAME --bid N --data PATH...    live verdict: bid / stop + walk-away price
  sold     NAME PRICE --team T            record a sale (or retention) in the state file
  undo                                    remove the last recorded sale
  status   [--data PATH...]               purses, squads and best players still unsold
"""

from __future__ import annotations

import argparse
import copy
import csv
import difflib
import json
import math
import re
import sqlite3
import sys
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

DEFAULT_CONFIG: dict = {
    "league": "Evergreen Heights",
    "season": "Season 7",
    "teams": 8,
    "purse_per_team": 10000,
    "squad_size": 12,
    "base_price": 100,
    "bid_increment": 50,
    "currency": "pts",
    "my_team": "",
    # {"2026": 0.5, "2025": 0.3, "2024": 0.2}; None = newest-first 0.5/0.3/0.2
    "season_weights": None,
    # {"Rahul S": "Rahul Sharma"} merges spellings of the same person
    "aliases": {},
    # {"Batter": 4, "Bowler": 4, "All-rounder": 3, "Wicketkeeper": 1}; None = derived
    "role_targets": None,
    # your own walk-away prices for named players, e.g. {"Ketav": 3500}; replaces the
    # computed walk-away in `advise` (still capped by your hard cap)
    "my_limits": {},
    # ceiling on any single player not listed in my_limits; None = no ceiling
    "my_max_per_player": None,
    "scoring": {
        "sr_weight": 0.5,  # credit for runs above/below par strike rate
        "wicket_value": None,  # runs per wicket; None = 0.75 x league runs-per-wicket
        "catch": 8,
        "stumping": 10,
        "run_out": 10,
        "shrink_matches": 3,  # small-sample shrinkage strength (matches)
        "spend_ratio": 0.95,  # share of spare purse teams actually spend
        "convexity": 1.25,  # >1 = stars cost disproportionately more
    },
}

ROLES = ("Batter", "Bowler", "All-rounder", "Wicketkeeper")
DEFAULT_WEIGHTS = (0.5, 0.3, 0.2)


def load_config(path: str | None) -> tuple[dict, bool]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not path:
        return cfg, False
    p = Path(path).expanduser()
    if not p.exists():
        raise SystemExit(f"error: config not found: {p}")
    user = json.loads(p.read_text(encoding="utf-8"))
    for k, v in user.items():
        if k == "scoring" and isinstance(v, dict):
            cfg["scoring"].update(v)
        else:
            cfg[k] = v
    return cfg, True


# --------------------------------------------------------------------------
# Reading files
# --------------------------------------------------------------------------

DATA_EXTS = {".csv", ".tsv", ".txt", ".xlsx", ".xlsm", ".db", ".sqlite", ".sqlite3"}
_XL = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _read_csv(path: Path) -> list[list[str]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [row for row in csv.reader(text.splitlines(), dialect) if any(c.strip() for c in row)]


def _col_index(ref: str) -> int:
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _read_xlsx(path: Path) -> list[tuple[str, list[list[str]]]]:
    sheets: list[tuple[str, list[list[str]]]] = []
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.iter(f"{_XL}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{_XL}t")))
        wb = ET.fromstring(z.read("xl/workbook.xml"))
        rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        relmap = {r.get("Id"): r.get("Target", "") for r in rels.iter(f"{_PKG_REL}Relationship")}
        for sheet in wb.iter(f"{_XL}sheet"):
            target = relmap.get(sheet.get(f"{_REL}id"), "")
            target = target.lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in names:
                continue
            root = ET.fromstring(z.read(target))
            rows: list[list[str]] = []
            for row in root.iter(f"{_XL}row"):
                cells: dict[int, str] = {}
                for pos, c in enumerate(row.findall(f"{_XL}c")):
                    ref = c.get("r")
                    idx = _col_index(ref) if ref else pos
                    kind = c.get("t")
                    v = c.find(f"{_XL}v")
                    if kind == "s" and v is not None and v.text is not None:
                        val = shared[int(v.text)]
                    elif kind == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter(f"{_XL}t"))
                    else:
                        val = v.text if v is not None and v.text is not None else ""
                    cells[idx] = val
                if cells and any(str(x).strip() for x in cells.values()):
                    rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            sheets.append((sheet.get("name", "Sheet"), rows))
    return sheets


def _read_sqlite(path: Path) -> list[tuple[str, list[list[str]]]]:
    out = []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")]
        for t in tables:
            cur = con.execute(f'SELECT * FROM "{t}"')
            header = [d[0] for d in cur.description]
            rows = [["" if v is None else str(v) for v in r] for r in cur.fetchall()]
            out.append((t, [header] + rows))
    finally:
        con.close()
    return out


def read_sources(paths: list[str]) -> tuple[list[tuple[str, list[list[str]]]], list[str]]:
    files: list[Path] = []
    warnings: list[str] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            files += sorted(x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in DATA_EXTS)
        elif p.is_file():
            files.append(p)
        else:
            raise SystemExit(f"error: data path not found: {p}")
    raw_tables: list[tuple[str, list[list[str]]]] = []
    for f in files:
        ext = f.suffix.lower()
        try:
            if ext in (".csv", ".tsv", ".txt"):
                raw_tables.append((f.name, _read_csv(f)))
            elif ext in (".xlsx", ".xlsm"):
                raw_tables += [(f"{f.name} :: {n}", rows) for n, rows in _read_xlsx(f)]
            elif ext in (".db", ".sqlite", ".sqlite3"):
                raw_tables += [(f"{f.name} :: {n}", rows) for n, rows in _read_sqlite(f)]
            else:
                warnings.append(f"skipped {f.name}: unsupported format (save as .xlsx or .csv)")
        except (zipfile.BadZipFile, ET.ParseError, sqlite3.Error, KeyError) as exc:
            warnings.append(f"could not read {f.name}: {exc}")
    if not files:
        warnings.append("no data files found")
    return raw_tables, warnings


# --------------------------------------------------------------------------
# Column mapping
# --------------------------------------------------------------------------


def _n(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


COMMON = {
    "player": {"player", "playername", "name", "players", "batsman", "batter", "bowler",
               "fielder", "fullname", "playerfullname"},
    "team": {"team", "teamname", "franchise", "club", "side", "previousteam"},
    "season": {"season", "year", "edition", "seasonno", "seasonyear", "seasonname"},
    "role": {"role", "playingrole", "playerrole", "skill", "speciality", "specialisation",
             "specialization", "playertype"},
    "batting_hand": {"battinghand", "battingstyle", "bats"},
    "bowling_style": {"bowlingstyle", "bowlingtype", "bowls"},
    "matches": {"matches", "mat", "mts", "matchesplayed", "games", "gp", "mp"},
    "catches": {"catches", "ct", "c", "catch", "ctc", "catchestaken"},
    "stumpings": {"stumpings", "st", "stumping", "stu", "stmp"},
    "run_outs": {"runouts", "ro", "runout", "directrunouts", "runoutsdirect", "directhits",
                 "runoutdirect"},
}
BAT = {
    "bat_innings": {"battinginnings", "batinnings", "batinns", "battinginns"},
    "not_outs": {"notout", "notouts"},
    "runs": {"battingruns", "runsscored", "batruns", "totalruns"},
    "balls": {"ballsfaced", "bf", "ballsplayed", "battingballs", "batballs"},
    "fours": {"4s", "fours", "4", "no4s", "boundaries4"},
    "sixes": {"6s", "sixes", "6", "no6s", "boundaries6"},
    "bat_avg": {"battingaverage", "batavg", "battingavg"},
    "bat_sr": {"battingsr", "battingstrikerate", "batsr", "batstrikerate"},
}
BAT_MARKERS = {"highestscore", "highestrun", "highestruns", "50s", "100s", "30s", "50", "100",
               "30", "ducks", "fifties", "hundreds", "thirties", "battinghand", "battingstyle"}
NEUTRAL = {"highest", "hs", "best", "rank", "pos", "sno", "srno", "tournament", "league", "competition"}
BOWL = {
    "bowl_innings": {"bowlinginnings", "bowlinns", "bowlinginns"},
    "overs": {"overs", "o", "ov", "oversbowled", "ovs"},
    "balls_bowled": {"ballsbowled", "bowlingballs", "bowlballs"},
    "runs_conceded": {"runsconceded", "runsgiven", "bowlingruns", "conceded", "rc", "bowlruns"},
    "wickets": {"wickets", "wkts", "w", "wkt", "wicket", "wicketstaken"},
    "maidens": {"maidens", "md", "mdns", "maiden"},
    "economy": {"economy", "econ", "eco", "er", "economyrate", "bowlingeconomy"},
    "bowl_avg": {"bowlingaverage", "bowlavg", "bowlingavg"},
    "bowl_sr": {"bowlingsr", "bowlingstrikerate", "bowlsr"},
    "dots": {"dots", "dotballs", "0s", "dot"},
}
BOWL_MARKERS = {"3w", "5w", "4w", "wides", "wd", "noballs", "nb", "bbi", "bestbowling",
                "3wickets", "5wickets", "bowlingstyle", "bowlingtype"}
BAT_AMBIG = {"innings": "bat_innings", "inns": "bat_innings", "inn": "bat_innings",
             "i": "bat_innings", "runs": "runs", "r": "runs", "balls": "balls", "b": "balls",
             "avg": "bat_avg", "average": "bat_avg", "ave": "bat_avg", "sr": "bat_sr",
             "strikerate": "bat_sr", "no": "not_outs", "m": "matches"}
BOWL_AMBIG = {"innings": "bowl_innings", "inns": "bowl_innings", "inn": "bowl_innings",
              "i": "bowl_innings", "runs": "runs_conceded", "r": "runs_conceded",
              "balls": "balls_bowled", "b": "balls_bowled", "avg": "bowl_avg",
              "average": "bowl_avg", "ave": "bowl_avg", "sr": "bowl_sr",
              "strikerate": "bowl_sr", "no": None, "m": "matches"}

_BAT_EXPLICIT = {a for s in BAT.values() for a in s}
_BOWL_EXPLICIT = {a for s in BOWL.values() for a in s}
_COMMON_ALL = {a for s in COMMON.values() for a in s}
KNOWN = _BAT_EXPLICIT | _BOWL_EXPLICIT | _COMMON_ALL | set(BAT_AMBIG) | BAT_MARKERS | BOWL_MARKERS | NEUTRAL

TEXT_FIELDS = ("player", "team", "season", "role", "batting_hand", "bowling_style")
COUNT_FIELDS = ("matches", "bat_innings", "not_outs", "runs", "balls", "fours", "sixes",
                "bowl_innings", "balls_bowled", "runs_conceded", "wickets", "maidens", "dots",
                "catches", "stumpings", "run_outs")


@dataclass
class Table:
    name: str
    header: list[str]
    rows: list[list[str]]
    mapping: dict[int, str]
    kind: str
    unmapped: list[str]
    season_hint: str | None


def _find_header(rows: list[list[str]]) -> int | None:
    for i, row in enumerate(rows[:15]):
        norms = [_n(c) for c in row]
        if any(h in COMMON["player"] for h in norms) and sum(h in KNOWN for h in norms) >= 2:
            return i
    return None


def _classify(norms: list[str]) -> str:
    has_bat = any(h in _BAT_EXPLICIT or h in BAT_MARKERS for h in norms)
    has_bowl = any(h in _BOWL_EXPLICIT or h in BOWL_MARKERS for h in norms)
    has_field = any(h in COMMON["catches"] | COMMON["stumpings"] | COMMON["run_outs"] for h in norms)
    if has_bat and has_bowl:
        return "combined"
    if has_bowl:
        return "bowling"
    if has_bat:
        return "batting"
    if has_field and not any(h in BAT_AMBIG for h in norms if h not in COMMON["matches"]):
        return "fielding"
    return "batting"


def map_columns(header: list[str]) -> tuple[dict[int, str], str, list[str]]:
    norms = [_n(h) for h in header]
    kind = _classify(norms)
    mapping: dict[int, str] = {}
    used: set[str] = set()
    seen_ambig: Counter = Counter()
    has_matches_col = any(h in COMMON["matches"] for h in norms)
    unmapped = []
    for i, h in enumerate(norms):
        target = None
        if not h:
            continue
        for key, aliases in COMMON.items():
            if h in aliases:
                target = key
                break
        if target is None:
            for group in (BAT, BOWL):
                for key, aliases in group.items():
                    if h in aliases:
                        target = key
                        break
                if target:
                    break
        if target is None and (h in BAT_AMBIG):
            if h == "m" and kind in ("bowling", "combined"):
                prev = norms[i - 1] if i else ""
                target = "maidens" if (prev in BOWL["overs"] or has_matches_col) else "matches"
            elif kind == "bowling":
                target = BOWL_AMBIG[h]
            elif kind == "combined":
                target = BAT_AMBIG[h] if seen_ambig[h] == 0 else BOWL_AMBIG[h]
                seen_ambig[h] += 1
            else:
                target = BAT_AMBIG[h]
        if target and target not in used:
            mapping[i] = target
            used.add(target)
        elif target:
            unmapped.append(f"{header[i]} (duplicate of {target})")
        elif h not in BAT_MARKERS | BOWL_MARKERS | NEUTRAL:
            unmapped.append(header[i])
    return mapping, kind, unmapped


def season_from_text(text: str) -> str | None:
    m = re.search(r"(?<!\d)((?:19|20)\d{2})(?!\d)", text)
    if m:
        return m.group(1)
    m = re.search(r"(?:^|[^a-z])(?:season|edition|s)[\s_\-]*0*(\d{1,2})(?!\d)", text, re.I)
    if m:
        return f"Season {int(m.group(1))}"
    return None


def norm_season(value: str) -> str:
    v = str(value).strip()
    if re.fullmatch(r"\d+(\.0)?", v):
        n = int(float(v))
        return str(n) if n >= 1900 else f"Season {n}"
    return season_from_text(v) or v


def season_sort_key(label: str):
    m = re.search(r"\d+", label)
    return (int(m.group()) if m else -1, label)


def build_tables(raw: list[tuple[str, list[list[str]]]]) -> tuple[list[Table], list[str]]:
    tables, warnings = [], []
    for name, rows in raw:
        hi = _find_header(rows)
        if hi is None:
            warnings.append(f"{name}: no header row with a player-name column found; skipped")
            continue
        header = rows[hi]
        mapping, kind, unmapped = map_columns(header)
        tables.append(Table(name, header, rows[hi + 1:], mapping, kind, unmapped,
                            season_from_text(name)))
    return tables, warnings


# --------------------------------------------------------------------------
# Aggregation
# --------------------------------------------------------------------------


def num(value) -> float | None:
    if value is None:
        return None
    s = str(value).strip().replace(",", "").rstrip("*")
    if s in ("", "-", "--", "NA", "N/A", "na", "n/a", "DNB", "dnb"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def overs_to_balls(value) -> float | None:
    s = str(value).strip()
    v = num(s)
    if v is None:
        return None
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.strip()
        if len(frac) == 1 and frac.isdigit() and int(frac) <= 5 and whole.strip().lstrip("-").isdigit():
            return int(whole) * 6 + int(frac)
    return v * 6


def pkey(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(name).lower()).split())


@dataclass
class SeasonLine:
    stats: dict = field(default_factory=lambda: defaultdict(float))
    known: set = field(default_factory=set)
    kinds: set = field(default_factory=set)


@dataclass
class Dataset:
    lines: dict  # (pkey, season) -> SeasonLine
    names: dict  # pkey -> display name
    roles: dict  # pkey -> Counter of raw role strings
    styles: dict  # pkey -> {"batting_hand": str, "bowling_style": str}
    teams: dict  # pkey -> {season: team}
    seasons: list  # newest first
    tables: list
    warnings: list
    aliases_applied: dict


def _derive_row(rec: dict) -> dict:
    if "overs" in rec:
        b = overs_to_balls(rec.pop("overs"))
        if b is not None and "balls_bowled" not in rec:
            rec["balls_bowled"] = b
    for k in list(rec):
        if k not in TEXT_FIELDS:
            rec[k] = num(rec[k])
            if rec[k] is None:
                del rec[k]
    if "balls" not in rec and rec.get("runs") and rec.get("bat_sr"):
        rec["balls"] = round(rec["runs"] * 100 / rec["bat_sr"])
    if "runs_conceded" not in rec:
        if "economy" in rec and "balls_bowled" in rec:
            rec["runs_conceded"] = rec["economy"] * rec["balls_bowled"] / 6
        elif "bowl_avg" in rec and rec.get("wickets"):
            rec["runs_conceded"] = rec["bowl_avg"] * rec["wickets"]
    if "balls_bowled" not in rec and "bowl_sr" in rec and rec.get("wickets"):
        rec["balls_bowled"] = rec["bowl_sr"] * rec["wickets"]
    return rec


def load_dataset(paths: list[str], cfg: dict) -> Dataset:
    raw, warnings = read_sources(paths)
    tables, w2 = build_tables(raw)
    warnings += w2
    alias_map = {pkey(a): pkey(b) for a, b in (cfg.get("aliases") or {}).items()}
    display_alias = {pkey(b): b for b in (cfg.get("aliases") or {}).values()}

    lines: dict = {}
    names: dict = defaultdict(Counter)
    roles: dict = defaultdict(Counter)
    teams: dict = defaultdict(dict)
    styles: dict = defaultdict(dict)
    aliases_applied: dict = {}
    seen_kind: dict = defaultdict(set)  # (pkey, season) -> {kind}
    dup_count: Counter = Counter()

    stat_fields = set(COUNT_FIELDS) | {"overs", "economy", "bat_avg", "bat_sr", "bowl_avg", "bowl_sr"}
    for t in tables:
        if "player" not in t.mapping.values():
            continue
        if not stat_fields & set(t.mapping.values()):
            warnings.append(f"{t.name}: no stat columns (looks like a player list) — skipped; "
                            "pass auction lists with --pool instead")
            continue
        has_matches = "matches" in t.mapping.values()
        per: dict = {}
        for row in t.rows:
            rec = {key: row[i] if i < len(row) else "" for i, key in t.mapping.items()}
            name = str(rec.get("player", "")).strip()
            if not name or _n(name) in ("total", "totals", "player", "name"):
                continue
            season = norm_season(rec["season"]) if str(rec.get("season", "")).strip() else t.season_hint
            if not season:
                season = "Unknown season"
            k = pkey(name)
            if k in alias_map:
                aliases_applied[name] = alias_map[k]
                k = alias_map[k]
            names[k][display_alias.get(k, name)] += 1
            if str(rec.get("role", "")).strip():
                roles[k][str(rec["role"]).strip()] += 1
            if str(rec.get("team", "")).strip():
                teams[k][season] = str(rec["team"]).strip()
            for sk in ("batting_hand", "bowling_style"):
                sv = str(rec.get(sk, "")).strip()
                if sv and sv != "-":
                    styles[k][sk] = sv
            rec = _derive_row(rec)
            line = per.setdefault((k, season), SeasonLine())
            for f in COUNT_FIELDS:
                if f in rec:
                    line.stats[f] += rec[f]
                    line.known.add(f)
            line.stats["_rows"] += 1
        for (k, season), line in per.items():
            if not has_matches:
                inn = line.stats.get("bat_innings") or line.stats.get("bowl_innings")
                line.stats["matches"] = inn if inn else line.stats["_rows"]
                line.known.add("matches_estimated")
            kinds = {"batting": {"runs", "balls"}, "bowling": {"wickets", "balls_bowled"},
                     "fielding": {"catches", "stumpings", "run_outs"}}
            for kind, flds in kinds.items():
                if line.known & flds:
                    if kind in seen_kind[(k, season)]:
                        dup_count[(t.name, kind, season)] += 1
                    seen_kind[(k, season)].add(kind)
            g = lines.setdefault((k, season), SeasonLine())
            for f in COUNT_FIELDS:
                if f == "matches":
                    continue
                if f in line.known:
                    g.stats[f] += line.stats[f]
                    g.known.add(f)
            g.stats["matches"] = max(g.stats.get("matches", 0), line.stats.get("matches", 0))
            if "matches_estimated" in line.known and "matches" not in g.known:
                g.known.add("matches_estimated")
            if has_matches:
                g.known.add("matches")
                g.known.discard("matches_estimated")
            g.kinds.add(t.kind)

    for (tname, kind, season), cnt in dup_count.items():
        warnings.append(f"{tname}: {kind} stats for {cnt} player(s) in {season} were already in another "
                        "table and have been ADDED together — remove duplicate files/sheets if unintended")
    seasons = sorted({s for (_, s) in lines}, key=season_sort_key, reverse=True)
    labels = {season_sort_key(s)[0] for s in seasons if s != "Unknown season"}
    if any(v >= 1900 for v in labels) and any(0 <= v < 1900 for v in labels) and not cfg.get("season_weights"):
        warnings.append("seasons mix years and season numbers; set season_weights in the config "
                        "so the newest season is weighted correctly")
    if "Unknown season" in seasons:
        warnings.append("some tables have no season column and no year/season in the file or sheet "
                        "name; rename files like batting_2025.csv or add a Season column")
    display = {k: c.most_common(1)[0][0] for k, c in names.items()}
    custom = {norm_season(k): float(v) for k, v in (cfg.get("season_weights") or {}).items()}
    if custom:  # explicit weights also define recency: highest weight = most recent season
        seasons.sort(key=lambda s: (custom.get(s, -1.0), season_sort_key(s)), reverse=True)
    return Dataset(lines, display, roles, styles, teams, seasons, tables, warnings, aliases_applied)


# --------------------------------------------------------------------------
# Rating
# --------------------------------------------------------------------------


def season_weights(ds: Dataset, cfg: dict) -> dict:
    custom = cfg.get("season_weights")
    if custom:
        w = {norm_season(k): float(v) for k, v in custom.items()}
        missing = [s for s in ds.seasons if s not in w]
        if missing:
            ds.warnings.append(f"season_weights has no weight for {', '.join(missing)}; those seasons are ignored")
        return {s: w.get(s, 0.0) for s in ds.seasons}
    out = {}
    for i, s in enumerate(ds.seasons):
        out[s] = DEFAULT_WEIGHTS[i] if i < len(DEFAULT_WEIGHTS) else DEFAULT_WEIGHTS[-1] / (2 ** (i - 2))
    return out


def season_pars(ds: Dataset) -> dict:
    agg = defaultdict(lambda: defaultdict(float))
    for (k, s), line in ds.lines.items():
        st, kn = line.stats, line.known
        a = agg[s]
        if "balls" in kn and st["balls"] > 0:
            a["runs"] += st["runs"]
            a["balls"] += st["balls"]
        if "runs_conceded" in kn and "balls_bowled" in kn and st["balls_bowled"] > 0:
            a["rc"] += st["runs_conceded"]
            a["bb"] += st["balls_bowled"]
        if "runs_conceded" in kn:
            a["rc_w"] += st["runs_conceded"]
            a["wk"] += st.get("wickets", 0)
        a["max_m"] = max(a["max_m"], st.get("matches", 0))
        team = ds.teams.get(k, {}).get(s)
        if team:
            a[("team", team)] = max(a[("team", team)], st.get("matches", 0))
    pars = {}
    for s, a in agg.items():
        pars[s] = {
            "par_sr": 100 * a["runs"] / a["balls"] if a["balls"] else 120.0,
            "par_rpb": a["rc"] / a["bb"] if a["bb"] else 8 / 6,
            "rpw": a["rc_w"] / a["wk"] if a["wk"] else 20.0,
            "max_matches": a["max_m"] or 1,
            "team_matches": {key[1]: v for key, v in a.items() if isinstance(key, tuple)},
        }
    return pars


def _role_from_text(text: str) -> str | None:
    t = text.lower()
    if "keep" in t or re.search(r"\bwk\b", t):
        return "Wicketkeeper"
    if "all" in t:
        return "All-rounder"
    if "bowl" in t:
        return "Bowler"
    if "bat" in t:
        return "Batter"
    return None


KIND_FIELDS = {"bat": {"runs", "balls"}, "bowl": {"wickets", "balls_bowled"},
               "field": {"catches", "stumpings", "run_outs"}}


def season_kinds(ds: Dataset) -> dict:
    """Which components (bat / bowl / field) each season's data covers."""
    kinds: dict = defaultdict(set)
    for (_, s), line in ds.lines.items():
        for c, flds in KIND_FIELDS.items():
            if line.known & flds:
                kinds[s].add(c)
    return kinds


def _combine(ss: list, kinds: dict, comps=("bat", "bowl", "field")) -> tuple[float, dict]:
    """Recency x matches weighted per-match rate, each component over only the
    seasons whose data covers it (a bowling-only season can't zero out batting)."""
    comp = {}
    for c in ("bat", "bowl", "field"):
        rows = [x for x in ss if c in kinds.get(x["season"], ()) and c in comps]
        wm = sum(x["weight"] * x["matches"] for x in rows)
        comp[c] = sum(x["weight"] * x[f"{c}_pts"] for x in rows) / wm if wm else 0.0
    return sum(comp.values()), comp


def rate_players(ds: Dataset, cfg: dict) -> dict:
    sc = cfg["scoring"]
    weights = season_weights(ds, cfg)
    pars = season_pars(ds)
    kinds = season_kinds(ds)
    newest = ds.seasons[0] if ds.seasons else None
    newest_complete = bool(newest) and {"bat", "bowl"} <= kinds.get(newest, set())
    if newest and not newest_complete:
        have = "/".join(sorted(kinds.get(newest, set()))) or "no"
        ds.warnings.append(f"{newest} has {have} data only — missing parts are rated from earlier "
                          f"seasons, and absence from {newest} is not flagged")
    w_max = max(weights.values()) if weights else 1.0
    per_player = defaultdict(list)
    for (k, s), line in ds.lines.items():
        per_player[k].append((s, line))

    raw = {}
    for k, items in per_player.items():
        seasons_out = []
        for s, line in sorted(items, key=lambda x: season_sort_key(x[0]), reverse=True):
            st, kn = line.stats, line.known
            p = pars[s]
            m = max(st.get("matches", 0), 1)
            runs = st.get("runs", 0)
            bat = runs
            if "balls" in kn and st["balls"] > 0:
                bat += sc["sr_weight"] * (runs - st["balls"] * p["par_sr"] / 100)
            wv = sc["wicket_value"] or min(max(0.75 * p["rpw"], 8), 30)
            bowl = st.get("wickets", 0) * wv
            if "runs_conceded" in kn and st.get("balls_bowled", 0) > 0:
                bowl += p["par_rpb"] * st["balls_bowled"] - st["runs_conceded"]
            fld = (st.get("catches", 0) * sc["catch"] + st.get("stumpings", 0) * sc["stumping"]
                   + st.get("run_outs", 0) * sc["run_out"])
            seasons_out.append({
                "season": s, "matches": m, "weight": weights.get(s, 0.0),
                "estimated_matches": "matches_estimated" in kn,
                "runs": runs, "balls": st.get("balls", 0) if "balls" in kn else None,
                "sr": round(100 * runs / st["balls"], 1) if st.get("balls") else None,
                "fours": st.get("fours"), "sixes": st.get("sixes"),
                "not_outs": st.get("not_outs", 0), "bat_innings": st.get("bat_innings"),
                "wickets": st.get("wickets", 0),
                "overs": round(st.get("balls_bowled", 0) // 6 + (st.get("balls_bowled", 0) % 6) / 10, 1)
                if st.get("balls_bowled") else 0,
                "balls_bowled": st.get("balls_bowled", 0),
                "economy": round(6 * st["runs_conceded"] / st["balls_bowled"], 2)
                if "runs_conceded" in kn and st.get("balls_bowled") else None,
                "catches": st.get("catches", 0), "stumpings": st.get("stumpings", 0),
                "run_outs": st.get("run_outs", 0),
                "bat_pts": bat, "bowl_pts": bowl, "field_pts": fld,
                "rate": (bat + bowl + fld) / m,
                "partial": sorted({"bat", "bowl"} - kinds.get(s, set())),
                # share of *their team's* games played (early exits are not absences)
                "participation": min(m / (p["team_matches"].get(ds.teams.get(k, {}).get(s))
                                          or p["max_matches"]), 1.0),
                "team": ds.teams.get(k, {}).get(s),
            })
        raw[k] = seasons_out

    # league prior for shrinkage: 35th percentile of established players
    est = []
    for k, ss in raw.items():
        wm = sum(x["weight"] * x["matches"] for x in ss)
        if wm > 0 and sum(x["matches"] for x in ss) >= 3:
            est.append(_combine(ss, kinds)[0])
    est.sort()
    prior = est[int(0.35 * (len(est) - 1))] if est else 0.0
    K = sc["shrink_matches"]
    # scale-free yardsticks so T5 box cricket and T20 both work
    floor = max(est[len(est) // 2], 0.5) if est else 1.0
    bpm = sorted(sum(x["balls_bowled"] for x in ss) / max(sum(x["matches"] for x in ss), 1)
                 for ss in raw.values() if any(x["balls_bowled"] for x in ss))
    regular_bowler = 0.5 * bpm[int(0.9 * (len(bpm) - 1))] if bpm else 6.0

    out = {}
    for k, ss in raw.items():
        wm = sum(x["weight"] * x["matches"] for x in ss)
        if wm <= 0:
            continue
        rate, comp = _combine(ss, kinds)
        n_eff = wm / w_max
        shrunk = (n_eff * rate + K * prior) / (n_eff + K)
        wsum = sum(x["weight"] for x in ss if x["weight"] > 0)
        avail = sum(x["weight"] * x["participation"] for x in ss) / wsum if wsum else 0.0
        score = shrunk * (0.7 + 0.3 * avail)
        total_m = sum(x["matches"] for x in ss)
        bb = sum(x["balls_bowled"] for x in ss)

        role_txt = ds.roles.get(k)
        role = _role_from_text(role_txt.most_common(1)[0][0]) if role_txt else None
        role_source = "data" if role else "inferred"
        if not role:
            if sum(x["stumpings"] for x in ss) > 0:
                role = "Wicketkeeper"
            else:
                bat_pos, bowl_pos = max(comp["bat"], 0), max(comp["bowl"], 0)
                share = bowl_pos / (bat_pos + bowl_pos) if bat_pos + bowl_pos > 0 else 0
                bowls = bb / max(total_m, 1) >= regular_bowler
                if bb > 0 and share > 0.65:  # value comes from the ball, even part-time
                    role = "Bowler"
                elif (bowls and share >= 0.3) or share >= 0.45:
                    role = "All-rounder"
                else:
                    role = "Batter"

        notes = []
        trend = None
        latest = next((x for x in ss if x["season"] == newest), None)
        older = [x for x in ss if x["season"] != newest and x["matches"] >= 2]
        if latest and latest["matches"] >= 2 and older:
            lk = tuple(kinds.get(newest, ()))
            lrate = sum(latest[f"{c}_pts"] for c in lk) / latest["matches"]
            orate = _combine(older, kinds, comps=lk)[0]
            base = max(abs(orate), floor)
            trend = (lrate - orate) / base
            if trend >= 0.2:
                notes.append(f"rising (+{trend:.0%})")
            elif trend <= -0.2:
                notes.append(f"declining ({trend:.0%})")
        if newest_complete and not latest:
            notes.append(f"did not play {newest}")
        if total_m < 4:
            notes.append(f"small sample ({total_m:g} matches)")
        if avail < 0.5 and total_m >= 1:
            notes.append(f"low availability ({avail:.0%})")
        if len(ss) >= 2:
            rates = [x["rate"] for x in ss if x["matches"] >= 2]
            if len(rates) >= 2 and (max(rates) - min(rates)) / max(abs(rate), floor) > 0.9:
                notes.append("inconsistent")
        if any(x["estimated_matches"] for x in ss):
            notes.append("matches estimated")

        out[k] = {
            "key": k, "name": ds.names[k], "role": role, "role_source": role_source,
            "score": round(score, 2), "raw_rate": round(rate, 2), "shrunk_rate": round(shrunk, 2),
            "bat_pm": round(comp["bat"], 1), "bowl_pm": round(comp["bowl"], 1),
            "field_pm": round(comp["field"], 1), "matches": total_m, "seasons_played": len(ss),
            "availability": round(avail, 2), "trend": round(trend, 2) if trend is not None else None,
            "notes": notes, "seasons": ss,
            "last_team": next((x["team"] for x in ss if x["team"]), None),
            "batting_hand": ds.styles.get(k, {}).get("batting_hand"),
            "bowling_style": ds.styles.get(k, {}).get("bowling_style"),
        }
    return out


# --------------------------------------------------------------------------
# Auction pool, state and valuation
# --------------------------------------------------------------------------


def match_name(name: str, keys, cutoff: float = 0.82) -> str | None:
    """Return the dataset key for *name*: exact, then initials form, then fuzzy."""
    k = pkey(name)
    if k in keys:
        return k
    # initials / surname forms: "r sharma" vs "rahul sharma"
    toks = k.split()
    cands = []
    for other in keys:
        ot = other.split()
        if len(toks) == len(ot) >= 2 and toks[-1] == ot[-1] and all(
                a == b or (len(a) == 1 and b.startswith(a)) or (len(b) == 1 and a.startswith(b))
                for a, b in zip(toks[:-1], ot[:-1])):
            cands.append(other)
    if len(cands) == 1:
        return cands[0]
    # every typed word appears in exactly one full name: "Satish Khengre" -> "Satish Khengre Eh 908",
    # "Gaurav" -> "Gaurav Pandit" (checked before fuzzy matching, which would pick "Aatish Khengre")
    if toks:
        hits = [o for o in keys if set(toks) <= set(o.split())]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            return None
    close = difflib.get_close_matches(k, list(keys), n=2, cutoff=cutoff)
    if len(close) == 1 or (len(close) == 2 and
                           difflib.SequenceMatcher(None, k, close[0]).ratio()
                           - difflib.SequenceMatcher(None, k, close[1]).ratio() > 0.05):
        return close[0]
    return None


def resolve_name(name: str, entries: dict, cutoff: float = 0.82) -> tuple[str | None, list[str]]:
    """Entry key for a typed name, matching both stats names and auction-list names.

    Returns (key, []) on a unique match, (None, [keys...]) when the name fits several
    players ("Rohan" with Rohan Patil and Rohan Pawar in the pool), else (None, []).
    """
    labels: dict = {}
    for k, e in entries.items():
        for lab in (k, pkey(e.get("pool_name") or ""), pkey(e.get("name") or "")):
            if lab:
                labels.setdefault(lab, k)
    pk = pkey(name)
    if pk in labels:
        return labels[pk], []
    toks = set(pk.split())
    if toks:
        hits = sorted({k for lab, k in labels.items() if toks <= set(lab.split())})
        if len(hits) == 1:
            return hits[0], []
        if len(hits) > 1:
            return None, hits
    hit = match_name(name, labels, cutoff=cutoff)
    return (labels[hit], []) if hit else (None, [])


def read_pool(path: str) -> list[dict]:
    p = Path(path).expanduser()
    if p.suffix.lower() in (".xlsx", ".xlsm"):
        rows = _read_xlsx(p)[0][1]
    else:
        rows = _read_csv(p)
    if not rows:
        return []
    header = [_n(h) for h in rows[0]]
    has_header = any(h in COMMON["player"] for h in header)
    if not has_header:
        return [{"player": r[0].strip()} for r in rows if r and r[0].strip()]
    idx = {h: i for i, h in enumerate(header)}
    pi = next(i for h, i in idx.items() if h in COMMON["player"])
    ri = next((i for h, i in idx.items() if h in COMMON["role"]), None)
    bi = next((i for h, i in idx.items() if h in {"baseprice", "base", "reserve", "reserveprice"}), None)
    ci = next((i for h, i in idx.items() if h in {"category", "set", "pool", "group", "grade"}), None)
    out = []
    for r in rows[1:]:
        if pi < len(r) and r[pi].strip():
            out.append({
                "player": r[pi].strip(),
                "role": r[ri].strip() if ri is not None and ri < len(r) else "",
                "base_price": num(r[bi]) if bi is not None and bi < len(r) else None,
                "category": r[ci].strip() if ci is not None and ci < len(r) else "",
            })
    return out


def read_history(path: str, keys) -> dict:
    """Past auction prices: CSV with Year, Team, Player, Price -> {key: [(year, price, team)]}."""
    rows = _read_csv(Path(path).expanduser())
    if not rows:
        return {}
    h = [_n(x) for x in rows[0]]
    col = lambda names: next((i for i, x in enumerate(h) if x in names), None)  # noqa: E731
    yi, ti = col({"year", "season", "auction"}), col({"team", "franchise", "buyer", "soldto"})
    pi, ci = col(COMMON["player"]), col({"price", "rs", "amount", "soldprice", "bid", "soldfor"})
    if pi is None or ci is None:
        raise SystemExit("error: history file needs Player and Price columns")
    out: dict = defaultdict(list)
    for r in rows[1:]:
        name = r[pi].strip() if pi < len(r) else ""
        price = num(r[ci]) if ci < len(r) else None
        if not name or price is None:
            continue
        k = match_name(name, keys, cutoff=0.85) or pkey(name)
        year = r[yi].strip() if yi is not None and yi < len(r) else ""
        team = r[ti].strip() if ti is not None and ti < len(r) else ""
        out[k].append((year, int(price), team))
    for k in out:
        out[k].sort(key=lambda x: season_sort_key(x[0]), reverse=True)
    return out


def load_state(path: str | None) -> dict:
    if not path:
        return {"sales": []}
    p = Path(path).expanduser()
    if not p.exists():
        return {"sales": []}
    return json.loads(p.read_text(encoding="utf-8"))


def save_state(path: str, state: dict) -> None:
    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _round_to(x: float, inc: float, floor: float) -> int:
    inc = inc or 1
    return int(max(floor, round(x / inc) * inc))


def build_board(ratings: dict, cfg: dict, pool: list[dict] | None, state: dict) -> dict:
    """Value every unsold pool player with the money and slots still available."""
    teams, purse, squad = cfg["teams"], cfg["purse_per_team"], cfg["squad_size"]
    base, inc = cfg["base_price"], cfg["bid_increment"]
    sc = cfg["scoring"]
    warnings = []

    entries: dict = {}
    if pool:
        # exact names claim their stats first; fuzzy matches only use what is left
        exact = {pkey(i["player"]) for i in pool if pkey(i["player"]) in ratings}
        for item in pool:
            pk = pkey(item["player"])
            if pk in entries:
                warnings.append(f"pool lists {item['player']} twice")
                continue
            if pk in exact:
                k = pk
            else:
                free = [x for x in ratings if x not in exact and x not in entries]
                k = match_name(item["player"], free, cutoff=0.85)
            if k:
                e = dict(ratings[k])
                if pkey(item["player"]) != k:
                    warnings.append(f"pool name '{item['player']}' matched to stats of '{e['name']}' — confirm")
                e["pool_name"] = item["player"]
            else:
                rt = _role_from_text(item.get("role") or "") or "Unknown"
                e = {"key": pkey(item["player"]), "name": item["player"], "role": rt,
                     "role_source": "pool", "score": None, "notes": ["NO DATA — new/unrated player"],
                     "matches": 0, "seasons": [], "bat_pm": None, "bowl_pm": None,
                     "field_pm": None, "availability": None, "trend": None, "last_team": None}
            if item.get("role") and _role_from_text(item["role"]):
                e["role"] = _role_from_text(item["role"])
            e["base"] = item.get("base_price") or base
            e["category"] = item.get("category", "")
            entries[e["key"]] = e
    else:
        for k, r in ratings.items():
            e = dict(r)
            e["base"] = base
            e["category"] = ""
            entries[k] = e

    sold_keys = {pkey(s["player"]) for s in state.get("sales", [])}
    for s in state.get("sales", []):
        k, _ = resolve_name(s["player"], entries)
        if k:
            sold_keys.add(k)
    spent = sum(s["price"] for s in state.get("sales", []))
    n_sold = len(state.get("sales", []))
    money_left = teams * purse - spent
    slots_left = max(teams * squad - n_sold, 0)

    unsold = [e for k, e in entries.items() if k not in sold_keys]
    rated = sorted([e for e in unsold if e["score"] is not None], key=lambda e: e["score"], reverse=True)
    unrated = [e for e in unsold if e["score"] is None]

    draftable = max(slots_left - len(unrated), 0)  # unrated players still take slots at ~base
    top = rated[:draftable]
    if len(rated) > draftable and draftable > 0:
        repl = rated[draftable]["score"]
    elif rated:
        repl = rated[-1]["score"] - max(0.05 * abs(rated[-1]["score"]), 0.5)
    else:
        repl = 0.0
    floor_cost = sum(e["base"] for e in top) + sum(e["base"] for e in unrated)
    surplus = max(money_left - floor_cost, 0) * sc["spend_ratio"]
    vorp = {e["key"]: max(e["score"] - repl, 0) ** sc["convexity"] for e in top}
    total_vorp = sum(vorp.values()) or 1.0
    team_cap = purse - (squad - 1) * base

    n = len(rated)
    for rank, e in enumerate(rated, 1):
        fair = e["base"] + surplus * vorp.get(e["key"], 0) / total_vorp
        fair = min(fair, team_cap)
        if rank <= teams:
            tier = "A"
        elif rank <= 3 * teams:
            tier = "B"
        elif rank <= 7 * teams:
            tier = "C"
        else:
            tier = "D"
        stretch = 1.2 if tier == "A" else 1.15 if tier == "B" else 1.1
        e.update({
            "rank": rank, "of": n, "tier": tier,
            "fair": _round_to(fair, inc, e["base"]),
            "open": _round_to(max(e["base"], 0.75 * fair), inc, e["base"]),
            "max": _round_to(min(fair * stretch, team_cap), inc, e["base"]),
            "likely_unsold": rank > draftable,
        })
    for e in unrated:
        e.update({"rank": None, "of": n, "tier": "?", "fair": int(e["base"]),
                  "open": int(e["base"]), "max": int(e["base"]), "likely_unsold": False})

    return {"players": rated + unrated, "money_left": money_left, "slots_left": slots_left,
            "replacement_score": round(repl, 2), "team_cap": team_cap, "warnings": warnings,
            "sold_keys": sold_keys, "entries": entries}


def team_summary(cfg: dict, state: dict, entries: dict) -> dict:
    teams = defaultdict(lambda: {"spent": 0, "players": []})
    for s in state.get("sales", []):
        t = teams[s["team"]]
        t["spent"] += s["price"]
        k, _ = resolve_name(s["player"], entries)
        role = entries[k]["role"] if k else s.get("role") or "Unknown"
        t["players"].append({"player": s["player"], "price": s["price"], "role": role})
    for t in teams.values():
        t["left"] = cfg["purse_per_team"] - t["spent"]
        t["slots_left"] = cfg["squad_size"] - len(t["players"])
        t["max_bid_now"] = (t["left"] - max(t["slots_left"] - 1, 0) * cfg["base_price"]
                            if t["slots_left"] > 0 else 0)
    return dict(teams)


def role_targets(cfg: dict) -> dict:
    if cfg.get("role_targets"):
        return {_role_from_text(k) or k: v for k, v in cfg["role_targets"].items()}
    s = cfg["squad_size"]
    ar = max(1, round(0.25 * s))
    bowl = max(1, round(0.33 * s))
    return {"Wicketkeeper": 1, "All-rounder": ar, "Bowler": bowl, "Batter": max(s - 1 - ar - bowl, 1)}


# --------------------------------------------------------------------------
# Output helpers
# --------------------------------------------------------------------------


def fmt_money(x, cfg) -> str:
    if x is None:
        return "-"
    return f"{int(x):,}"


def _f(x, nd=1) -> str:
    if x is None:
        return "-"
    if isinstance(x, float) and x.is_integer():
        return f"{int(x)}"
    return f"{x:.{nd}f}" if isinstance(x, float) else str(x)


def md_table(headers: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def _strip(e: dict) -> dict:
    return {k: v for k, v in e.items() if k not in ("seasons",)}


def _emit_json(obj) -> None:
    print(json.dumps(obj, indent=2, default=lambda o: sorted(o) if isinstance(o, set) else str(o)))


def _setup(args) -> tuple[dict, Dataset, dict, dict, list[str]]:
    cfg, have_cfg = load_config(args.config)
    ds = load_dataset(args.data, cfg)
    ratings = rate_players(ds, cfg)
    state = load_state(getattr(args, "state", None))
    pool = read_pool(args.pool) if getattr(args, "pool", None) else None
    board = build_board(ratings, cfg, pool, state)
    if getattr(args, "history", None):
        hist = read_history(args.history, board["entries"])
        for e in board["entries"].values():
            if hist.get(e["key"]):
                year, price, team = hist[e["key"]][0]
                e["last_price"], e["last_sold"] = price, f"{price:,} ({' '.join(x for x in (year, team) if x)})"
                e["price_history"] = hist[e["key"]]
    notes = list(ds.warnings) + board["warnings"]
    if not have_cfg:
        notes.insert(0, "no --config given: using placeholder auction settings "
                        f"({cfg['teams']} teams x {cfg['purse_per_team']:,} purse, squad "
                        f"{cfg['squad_size']}, base {cfg['base_price']}) — prices are illustrative")
    if not pool:
        notes.append("no --pool given: every player in the data is treated as available")
    return cfg, ds, ratings, board, notes


def _find(board: dict, ratings: dict, name: str) -> dict | None:
    k, several = resolve_name(name, board["entries"])
    if k:
        return next((e for e in board["players"] if e["key"] == k), board["entries"][k])
    if several:  # never fall through to a stats-only player when the pool name is ambiguous
        return None
    k = match_name(name, ratings)
    return ratings.get(k) if k else None


def _suggest(name: str, board: dict) -> str:
    _, several = resolve_name(name, board["entries"])
    if several:
        return "several players match — use the full name: " + ", ".join(
            board["entries"][k].get("pool_name") or board["entries"][k]["name"] for k in several)
    keys = list(board["entries"])
    close = difflib.get_close_matches(pkey(name), keys, n=5, cutoff=0.5)
    return ", ".join(board["entries"][k]["name"] for k in close) or "none"


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------


def cmd_inspect(args) -> int:
    cfg, _ = load_config(args.config)
    ds = load_dataset(args.data, cfg)
    info = {"tables": [], "seasons": ds.seasons, "players": len(ds.names),
            "warnings": ds.warnings, "possible_duplicates": []}
    for t in ds.tables:
        info["tables"].append({
            "table": t.name, "kind": t.kind, "rows": len(t.rows),
            "season_from_name": t.season_hint,
            "mapped": {t.header[i]: key for i, key in sorted(t.mapping.items())},
            "ignored_columns": t.unmapped,
        })
    keys = sorted(ds.names)
    for i, a in enumerate(keys):
        for b in keys[i + 1:]:
            ta, tb = a.split(), b.split()
            initial_form = (len(ta) == len(tb) >= 2 and ta[0] == tb[0]
                            and (ta[-1].startswith(tb[-1]) or tb[-1].startswith(ta[-1])))
            if initial_form or difflib.SequenceMatcher(None, a, b).ratio() >= 0.88:
                info["possible_duplicates"].append([ds.names[a], ds.names[b]])
    per_season = Counter(s for (_, s) in ds.lines)
    info["players_per_season"] = dict(sorted(per_season.items(), key=lambda x: season_sort_key(x[0]), reverse=True))
    if args.json:
        _emit_json(info)
        return 0
    print(f"# Data check — {len(ds.tables)} table(s), {len(ds.names)} players")
    print(f"Seasons (newest first): {', '.join(f'{s} ({per_season[s]} players)' for s in ds.seasons) or 'none'}\n")
    for t in info["tables"]:
        print(f"## {t['table']}  [{t['kind']}, {t['rows']} rows, season from name: {t['season_from_name'] or '-'}]")
        print("  mapped:  " + ", ".join(f"{h} -> {k}" for h, k in t["mapped"].items()))
        if t["ignored_columns"]:
            print("  ignored: " + ", ".join(t["ignored_columns"]))
    if info["possible_duplicates"]:
        print("\n## Possible duplicate names (add to config 'aliases' if same person)")
        for a, b in info["possible_duplicates"]:
            print(f"  - {a}  <->  {b}")
    if ds.warnings:
        print("\n## Warnings")
        for w in ds.warnings:
            print(f"  - {w}")
    return 0


def cmd_rank(args) -> int:
    cfg, ds, ratings, board, notes = _setup(args)
    players = board["players"]
    if args.role:
        want = _role_from_text(args.role) or args.role
        players = [e for e in players if e["role"] == want]
    if args.top:
        players = players[: args.top]
    if args.csv:
        with open(Path(args.csv).expanduser(), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["rank", "player", "role", "tier", "score", "bat_pm", "bowl_pm", "field_pm",
                        "matches", "availability", "trend", "open", "target", "max", "last_sold",
                        "last_team", "notes"])
            for e in board["players"]:
                w.writerow([e["rank"], e["name"], e["role"], e["tier"], e["score"], e["bat_pm"],
                            e["bowl_pm"], e["field_pm"], e["matches"], e["availability"], e["trend"],
                            e["open"], e["fair"], e["max"], e.get("last_price") or "",
                            e.get("last_team") or "",
                            "; ".join(e["notes"])])
    if args.json:
        _emit_json({"league": cfg["league"], "season": cfg["season"], "seasons_used": ds.seasons,
                    "money_left": board["money_left"], "slots_left": board["slots_left"],
                    "notes": notes, "players": [_strip(e) for e in players]})
        return 0
    cur = cfg["currency"]
    print(f"# {cfg['league']} {cfg['season']} — auction board ({cur})")
    print(f"Data: {', '.join(ds.seasons)} | money left in auction: {fmt_money(board['money_left'], cfg)} "
          f"| slots left: {board['slots_left']} | single-player cap: {fmt_money(board['team_cap'], cfg)}\n")
    rows = []
    for e in players:
        rows.append([e["rank"] or "-", e["name"], e["role"], e["tier"], _f(e["score"]),
                     f"{_f(e['bat_pm'])}/{_f(e['bowl_pm'])}/{_f(e['field_pm'])}",
                     _f(e["matches"], 0), fmt_money(e["open"], cfg), fmt_money(e["fair"], cfg),
                     fmt_money(e["max"], cfg), fmt_money(e.get("last_price"), cfg),
                     "; ".join(e["notes"] + (["likely unsold"] if e.get("likely_unsold") else []))])
    print(md_table(["#", "Player", "Role", "Tier", "Impact", "Bat/Bowl/Fld pm", "M",
                    "Open", "Target", "Max", "Last sold", "Notes"], rows))
    if notes:
        print("\nNotes:")
        for n in notes:
            print(f"- {n}")
    return 0


def _player_card(e: dict, cfg: dict) -> str:
    lines = [f"## {e['name']} — {e['role']}"
             + (f", Tier {e['tier']} (#{e['rank']} of {e['of']})" if e.get("rank") else "")]
    if e.get("score") is None:
        lines.append("No stats in the data. Treat as unrated: base price unless you have scouting info.")
        return "\n".join(lines)
    lines.append(f"Impact {e['score']} per match (bat {e['bat_pm']}, bowl {e['bowl_pm']}, "
                 f"field {e['field_pm']}) | {e['matches']:g} matches over {e['seasons_played']} season(s) "
                 f"| availability {e['availability']:.0%}"
                 + (f" | last team {e['last_team']}" if e.get("last_team") else ""))
    style = " · ".join(x for x in (e.get("batting_hand"), e.get("bowling_style")) if x)
    if style:
        lines.append(f"Style: {style}")
    if "fair" in e:
        lines.append(f"Price band: open {fmt_money(e['open'], cfg)} · target {fmt_money(e['fair'], cfg)} "
                     f"· max {fmt_money(e['max'], cfg)} {cfg['currency']}")
    if e.get("price_history"):
        lines.append("Auction history: " + ", ".join(f"{y} {p:,}" + (f" ({t})" if t else "")
                                                     for y, p, t in e["price_history"]))
    if e["notes"]:
        lines.append("Flags: " + "; ".join(e["notes"]))
    rows = []
    for s in e["seasons"]:
        rows.append([s["season"] + (" (" + "/".join(s["partial"]) + " missing)" if s.get("partial") else ""),
                     _f(s["matches"], 0), _f(s["runs"], 0), _f(s["sr"]),
                     f"{_f(s['fours'], 0)}/{_f(s['sixes'], 0)}", _f(s["overs"]), _f(s["wickets"], 0),
                     _f(s["economy"], 2), f"{_f(s['catches'], 0)}/{_f(s['stumpings'], 0)}/{_f(s['run_outs'], 0)}",
                     _f(round(s["rate"], 1))])
    lines.append(md_table(["Season", "M", "Runs", "SR", "4s/6s", "Ov", "Wkts", "Econ", "Ct/St/RO", "Impact pm"], rows))
    return "\n".join(lines)


def cmd_player(args) -> int:
    cfg, ds, ratings, board, notes = _setup(args)
    e = _find(board, ratings, args.name)
    if not e:
        print(f"No player matching '{args.name}'. Closest: {_suggest(args.name, board)}")
        return 1
    if args.json:
        _emit_json(e)
        return 0
    print(_player_card(e, cfg))
    return 0


def cmd_compare(args) -> int:
    cfg, ds, ratings, board, notes = _setup(args)
    found = []
    for name in args.names:
        e = _find(board, ratings, name)
        if not e:
            print(f"No player matching '{name}'. Closest: {_suggest(name, board)}")
            return 1
        found.append(e)
    if args.json:
        _emit_json([_strip(e) for e in found])
        return 0
    rows = []
    for e in found:
        rows.append([e["name"], e["role"], e.get("tier", "-"), _f(e.get("score")), _f(e.get("bat_pm")),
                     _f(e.get("bowl_pm")), _f(e.get("field_pm")), _f(e.get("matches"), 0),
                     f"{e['availability']:.0%}" if e.get("availability") is not None else "-",
                     fmt_money(e.get("fair"), cfg), fmt_money(e.get("max"), cfg), "; ".join(e["notes"])])
    print(md_table(["Player", "Role", "Tier", "Impact", "Bat pm", "Bowl pm", "Fld pm", "M", "Avail",
                    "Target", "Max", "Flags"], rows))
    return 0


def cmd_advise(args) -> int:
    cfg, ds, ratings, board, notes = _setup(args)
    state = load_state(args.state)
    e = _find(board, ratings, args.name)
    if not e:
        print(f"No player matching '{args.name}'. Closest: {_suggest(args.name, board)}")
        return 1
    if e["key"] in board["sold_keys"]:
        print(f"{e['name']} is already recorded as sold. Use `undo` if that was a mistake.")
        return 1
    if "fair" not in e:
        print(f"{e['name']} has stats but is not in the auction pool file. Add them to the pool "
              "(or drop --pool) to get a price.")
        return 1
    teams = team_summary(cfg, state, board["entries"])
    my = cfg.get("my_team") or ""
    mine = next((v for t, v in teams.items() if t.lower() == my.lower()), None) if my else None
    if mine is None:
        mine = {"spent": 0, "players": [], "left": cfg["purse_per_team"], "slots_left": cfg["squad_size"],
                "max_bid_now": cfg["purse_per_team"] - (cfg["squad_size"] - 1) * cfg["base_price"]}
    targets = role_targets(cfg)
    have = Counter(p["role"] for p in mine["players"])
    need_txt = ""
    adj = 1.0
    if e["role"] in targets:
        want = targets[e["role"]]
        need_txt = f"{e['role']}s {have[e['role']]}/{want}"
        adj = 1.08 if have[e["role"]] < want else 0.85
    remaining_same = [p for p in board["players"] if p["role"] == e["role"] and p["key"] != e["key"]
                      and p.get("tier") in ("A", "B")]
    scarce = e.get("tier") in ("A", "B") and len(remaining_same) <= 2
    if scarce:
        adj = min(adj + 0.07, 1.12)
    stats_walk = _round_to(e["max"] * adj, cfg["bid_increment"], e["base"])
    own = None
    for lname, lprice in (cfg.get("my_limits") or {}).items():
        if resolve_name(lname, board["entries"])[0] == e["key"]:
            own = int(lprice)
    if own is not None:
        walk, limit_src = own, "your limit"
    elif cfg.get("my_max_per_player") and stats_walk > cfg["my_max_per_player"]:
        walk, limit_src = int(cfg["my_max_per_player"]), "your per-player ceiling"
    else:
        walk, limit_src = stats_walk, "stats"
    if walk > mine["max_bid_now"]:
        walk, limit_src = mine["max_bid_now"], "your hard cap"
    target = min(e["fair"], walk)
    bid = args.bid
    nxt = bid + cfg["bid_increment"]
    if mine["slots_left"] <= 0:
        verdict = "STOP — your squad is full"
    elif nxt > mine["max_bid_now"]:
        verdict = f"STOP — can't afford: next bid {nxt:,} exceeds your hard cap {mine['max_bid_now']:,}"
    elif e.get("score") is None and own is None:
        verdict = ("CAUTION — no stats for this player; bid only on scouting knowledge, "
                   f"keep it near base ({e['base']:,})")
    elif nxt == walk:
        verdict = f"BID — last one: {nxt:,} is your walk-away"
    elif nxt <= target:
        verdict = f"BID — {target - nxt:,} under target"
    elif nxt <= walk:
        verdict = f"BID (stretch) — above target, still under walk-away {walk:,}"
    else:
        verdict = f"STOP — {nxt:,} is above walk-away {walk:,}"
    out = {
        "player": e["name"], "role": e["role"], "tier": e.get("tier"), "rank": e.get("rank"),
        "current_bid": bid, "next_bid": nxt, "target": target, "walk_away": walk,
        "walk_away_source": limit_src, "stats_walk_away": stats_walk,
        "your_hard_cap": mine["max_bid_now"], "your_purse_left": mine["left"],
        "your_slots_left": mine["slots_left"], "verdict": verdict,
        "role_need": need_txt, "scarce": scarce, "notes": e["notes"],
        "impact": e.get("score"), "bat_pm": e.get("bat_pm"), "bowl_pm": e.get("bowl_pm"),
        "field_pm": e.get("field_pm"), "last_sold": e.get("last_sold"),
    }
    if args.json:
        _emit_json(out)
        return 0
    print(f"**{verdict}**")
    print(f"{e['name']} — {e['role']}" + (f", Tier {e['tier']} (#{e['rank']} of {e['of']})" if e.get("rank") else ""))
    src = "" if limit_src == "stats" else f" ({limit_src}; stats say {stats_walk:,})"
    print(f"Bid now {bid:,} → next {nxt:,} | target {target:,} | walk-away {walk:,}{src} | "
          f"your cap {mine['max_bid_now']:,} ({mine['left']:,} left, {mine['slots_left']} slots)")
    if e.get("score") is not None:
        print(f"Why: impact {e['score']}/match (bat {e['bat_pm']}, bowl {e['bowl_pm']}, field {e['field_pm']}), "
              f"{e['matches']:g} matches, availability {e['availability']:.0%}"
              + (f"; {'; '.join(e['notes'])}" if e["notes"] else ""))
    extra = []
    if e.get("last_sold"):
        extra.append(f"last sold {e['last_sold']}")
    if need_txt:
        extra.append(f"your {need_txt}")
    if scarce:
        extra.append(f"only {len(remaining_same)} other Tier A/B {e['role']}s left")
    if not cfg.get("my_team"):
        extra.append("my_team not set in config — purse/needs assume an empty squad")
    if extra:
        print("Context: " + "; ".join(extra))
    return 0


def cmd_sold(args) -> int:
    cfg, _ = load_config(args.config)
    state = load_state(args.state)
    name = args.name
    for names in ([{pkey(i["player"]): i["player"] for i in read_pool(args.pool)}] if args.pool else []) + \
            ([load_dataset(args.data, cfg).names] if args.data else []):
        k, several = resolve_name(name, {k: {"name": v} for k, v in names.items()}, cutoff=0.85)
        if several:
            print(f"'{name}' matches several players: {', '.join(names[x] for x in several)}. "
                  "Use the full name.")
            return 1
        if k:
            name = names[k]
            break
    if any(pkey(s["player"]) == pkey(name) for s in state["sales"]):
        print(f"{name} is already recorded as sold; use `undo` first to change it.")
        return 1
    if args.price < cfg["base_price"] and not args.retained:
        print(f"warning: price {args.price:,} is below base price {cfg['base_price']:,}")
    state["sales"].append({"player": name, "team": args.team, "price": args.price,
                           "retained": bool(args.retained)})
    save_state(args.state, state)
    spent = sum(s["price"] for s in state["sales"] if s["team"].lower() == args.team.lower())
    count = sum(1 for s in state["sales"] if s["team"].lower() == args.team.lower())
    left = cfg["purse_per_team"] - spent
    if pkey(name) != pkey(args.name):
        print(f"(matched '{args.name}' to '{name}' in the stats — `undo` if wrong)")
    msg = (f"Recorded: {name} → {args.team} for {args.price:,}. {args.team}: {count}/{cfg['squad_size']} "
           f"players, {left:,} left.")
    if left < 0:
        msg += " WARNING: over purse — check the price."
    print(msg)
    return 0


def cmd_undo(args) -> int:
    state = load_state(args.state)
    if not state["sales"]:
        print("Nothing to undo.")
        return 1
    last = state["sales"].pop()
    save_state(args.state, state)
    print(f"Removed: {last['player']} → {last['team']} for {last['price']:,}")
    return 0


def cmd_status(args) -> int:
    cfg, _ = load_config(args.config)
    state = load_state(args.state)
    entries: dict = {}
    board = None
    if args.data:
        _, ds, ratings, board, notes = _setup(args)
        entries = board["entries"]
    teams = team_summary(cfg, state, entries)
    if args.json:
        _emit_json({"teams": teams, "sales": state["sales"],
                    "best_unsold": [_strip(e) for e in board["players"][:15]] if board else []})
        return 0
    rows = [[t, len(v["players"]), fmt_money(v["spent"], cfg), fmt_money(v["left"], cfg),
             v["slots_left"], fmt_money(v["max_bid_now"], cfg)]
            for t, v in sorted(teams.items(), key=lambda x: -x[1]["left"])]
    print(f"# Auction status — {len(state['sales'])} sold, "
          f"{sum(s['price'] for s in state['sales']):,} {cfg['currency']} spent")
    if rows:
        print(md_table(["Team", "Players", "Spent", "Left", "Slots left", "Max bid now"], rows))
    my = cfg.get("my_team")
    if my:
        mine = next((v for t, v in teams.items() if t.lower() == my.lower()), None)
        targets = role_targets(cfg)
        have = Counter(p["role"] for p in mine["players"]) if mine else Counter()
        print(f"\n## {my} — needs")
        print(", ".join(f"{r}: {have[r]}/{n}" for r, n in targets.items()))
    if board:
        print("\n## Best still available")
        rows = [[e["rank"] or "-", e["name"], e["role"], e["tier"], _f(e["score"]),
                 fmt_money(e["fair"], cfg), fmt_money(e["max"], cfg)] for e in board["players"][:15]]
        print(md_table(["#", "Player", "Role", "Tier", "Impact", "Target", "Max"], rows))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Cricket auction analyzer (stdlib only)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, data_required=True, pool=True):
        p.add_argument("--data", nargs="+", required=data_required,
                       help="stats files or folders (.csv .xlsx .db)")
        p.add_argument("--config", help="auction config JSON")
        p.add_argument("--state", default="auction_state.json", help="sales state file")
        if pool:
            p.add_argument("--pool", help="auction list (CSV/XLSX with a Player column)")
        p.add_argument("--history", help="past auction prices CSV (Year, Team, Player, Price)")
        p.add_argument("--json", action="store_true", help="machine-readable output")

    p = sub.add_parser("inspect", help="check how the data was read")
    p.add_argument("--data", nargs="+", required=True)
    p.add_argument("--config")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_inspect)

    p = sub.add_parser("rank", help="auction board with price bands")
    common(p)
    p.add_argument("--top", type=int)
    p.add_argument("--role", help="Batter / Bowler / All-rounder / Wicketkeeper")
    p.add_argument("--csv", help="also write the full board to this CSV")
    p.set_defaults(func=cmd_rank)

    p = sub.add_parser("player", help="one player's card")
    p.add_argument("name")
    common(p)
    p.set_defaults(func=cmd_player)

    p = sub.add_parser("compare", help="compare players")
    p.add_argument("names", nargs="+")
    common(p)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("advise", help="live bid advice")
    p.add_argument("name")
    p.add_argument("--bid", type=int, required=True, help="current highest bid")
    common(p)
    p.set_defaults(func=cmd_advise)

    p = sub.add_parser("sold", help="record a sale or retention")
    p.add_argument("name")
    p.add_argument("price", type=int)
    p.add_argument("--team", required=True)
    p.add_argument("--retained", action="store_true")
    p.add_argument("--data", nargs="+", help="match the name against the stats")
    p.add_argument("--pool", help="match the name against the auction list first")
    p.add_argument("--history", help="accepted for a uniform command line; unused")
    p.add_argument("--config")
    p.add_argument("--state", default="auction_state.json")
    p.set_defaults(func=cmd_sold)

    p = sub.add_parser("undo", help="remove the last sale")
    p.add_argument("--state", default="auction_state.json")
    p.set_defaults(func=cmd_undo)

    p = sub.add_parser("status", help="team purses and best players left")
    common(p, data_required=False)
    p.set_defaults(func=cmd_status)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
