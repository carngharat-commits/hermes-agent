"""Tests for optional-skills/sports/cricket-auction-analyst/scripts."""

import csv
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

SKILL_DIR = Path(__file__).resolve().parents[2] / "optional-skills" / "sports" / "cricket-auction-analyst"
sys.path.insert(0, str(SKILL_DIR / "scripts"))

import auction_analyzer as aa  # noqa: E402
import cricheroes_pdf_to_csv as pdfconv  # noqa: E402

BAT_HEADER = ["Player Name", "Team Name", "Batting Hand", "Mat", "Inns", "Runs", "Balls", "Highest",
              "N/O", "Avg", "SR", "4s", "6s"]
BOWL_HEADER = ["Player Name", "Team Name", "Bowling Style", "Mat", "Inns", "Overs", "Runs", "Wickets",
               "Highest", "Maidens", "Avg", "Econ", "SR"]


def _write_csv(path: Path, header, rows):
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


@pytest.fixture
def league(tmp_path):
    """Two seasons, six players, CricHeroes-shaped files."""
    d = tmp_path / "data"
    d.mkdir()
    _write_csv(d / "batting_2024.csv", BAT_HEADER, [
        ["Star Allrounder", "A", "RHB", 7, 7, 70, 60, "20*", 2, 14, 116.7, 6, 1],
        ["Solid Batter", "B", "LHB", 7, 7, 50, 55, 15, 1, 8.3, 90.9, 4, 0],
        ["Tail Ender", "A", "RHB", 7, 2, 3, 8, 2, 0, 1.5, 37.5, 0, 0],
        ["Part Timer", "B", "RHB", 7, 5, 20, 25, 8, 1, 5, 80, 1, 0],
    ])
    _write_csv(d / "bowling_2024.csv", BOWL_HEADER, [
        ["Star Allrounder", "A", "Right-arm fast", 7, 7, "7.0", 40, 6, 2, 0, 6.67, 5.71, 7],
        ["Strike Bowler", "B", "Left-arm fast", 7, 7, "6.4", 38, 7, 3, 0, 5.43, 5.7, 5.71],
        ["Tail Ender", "A", "Right-arm Leg Break", 7, 7, "7.0", 60, 1, 1, 0, 60, 8.57, 42],
    ])
    _write_csv(d / "batting_season6.csv", BAT_HEADER, [
        ["Star Allrounder", "A", "RHB", 8, 8, 80, 70, "22*", 3, 16, 114.3, 7, 1],
        ["Solid Batter", "B", "LHB", 8, 8, 45, 52, 12, 2, 7.5, 86.5, 3, 0],
        ["One Gamer", "C", "RHB", 1, 1, 25, 10, "25*", 1, 0, 250, 3, 1],
        ["Tail Ender", "A", "RHB", 8, 2, 4, 9, 3, 1, 4, 44.4, 0, 0],
    ])
    _write_csv(d / "bowling_season6.csv", BOWL_HEADER, [
        ["Star Allrounder", "A", "Right-arm fast", 8, 8, "8.0", 44, 7, 2, 0, 6.29, 5.5, 6.86],
        ["Strike Bowler", "B", "Left-arm fast", 8, 8, "7.2", 45, 8, 3, 0, 5.63, 6.14, 5.5],
        ["Tail Ender", "A", "Right-arm Leg Break", 8, 8, "8.0", 70, 2, 1, 0, 35, 8.75, 24],
    ])
    cfg = {"teams": 2, "purse_per_team": 1000, "squad_size": 3, "base_price": 50,
           "bid_increment": 10, "my_team": "Mine",
           "season_weights": {"Season 6": 0.6, "2024": 0.4}}
    (tmp_path / "config.json").write_text(json.dumps(cfg))
    return tmp_path


def _run_json(capsys, argv):
    assert aa.main(argv + ["--json"]) == 0
    return json.loads(capsys.readouterr().out)


def _flags(root, pool=None):
    f = ["--data", str(root / "data"), "--config", str(root / "config.json"),
         "--state", str(root / "state.json")]
    if pool:
        f += ["--pool", str(pool)]
    return f


# ---------------------------------------------------------------- parsing


class TestParsing:
    def test_overs_notation(self):
        assert aa.overs_to_balls("3.4") == 22
        assert aa.overs_to_balls("7.0") == 42
        assert aa.overs_to_balls("10") == 60
        assert aa.overs_to_balls("2.67") == pytest.approx(16.02)

    def test_bowling_sheet_runs_mean_conceded(self):
        mapping, kind, _ = aa.map_columns(BOWL_HEADER)
        assert kind == "bowling"
        assert set(mapping.values()) >= {"runs_conceded", "bowl_innings", "wickets", "overs"}
        assert "runs" not in mapping.values()

    def test_batting_sheet(self):
        mapping, kind, _ = aa.map_columns(BAT_HEADER)
        assert kind == "batting"
        assert {"runs", "balls", "not_outs", "bat_innings"} <= set(mapping.values())

    def test_combined_sheet_duplicate_headers(self):
        mapping, kind, _ = aa.map_columns(["Player", "Mat", "Runs", "4s", "Overs", "Runs", "Wkts"])
        assert kind == "combined"
        by_col = {i: k for i, k in mapping.items()}
        assert by_col[2] == "runs" and by_col[5] == "runs_conceded"

    def test_scorecard_m_after_o_is_maidens(self):
        mapping, _, _ = aa.map_columns(["Bowler", "O", "M", "R", "W"])
        assert mapping[2] == "maidens"
        assert mapping[3] == "runs_conceded"

    @pytest.mark.parametrize("text,expected", [
        ("batting_2025.csv", "2025"),
        ("EHPL S6 Bowling", "Season 6"),
        ("Evergreen Heights Premier League - Season 6", "Season 6"),
        ("runs_1.csv", None),
    ])
    def test_season_from_text(self, text, expected):
        assert aa.season_from_text(text) == expected

    def test_xlsx_reader(self, tmp_path):
        path = tmp_path / "stats.xlsx"
        sheet = ('<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                 '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
                 '<c r="C1" t="inlineStr"><is><t>Runs</t></is></c></row>'
                 '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>5</v></c><c r="C2"><v>61</v></c></row>'
                 '</sheetData></worksheet>')
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("xl/workbook.xml",
                       '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                       'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                       '<sheets><sheet name="Batting 2025" sheetId="1" r:id="rId1"/></sheets></workbook>')
            z.writestr("xl/_rels/workbook.xml.rels",
                       '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("xl/sharedStrings.xml",
                       '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                       '<si><t>Player</t></si><si><t>Mat</t></si><si><t>Asha Rao</t></si></sst>')
            z.writestr("xl/worksheets/sheet1.xml", sheet)
        ds = aa.load_dataset([str(path)], aa.load_config(None)[0])
        assert ds.seasons == ["2025"]
        line = ds.lines[("asha rao", "2025")]
        assert line.stats["runs"] == 61 and line.stats["matches"] == 5

    def test_sqlite_reader(self, tmp_path):
        db = tmp_path / "league.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE bowling (season TEXT, player TEXT, mat INT, overs TEXT, runs INT, wkts INT)")
        con.execute("INSERT INTO bowling VALUES ('2025', 'Asha Rao', 6, '5.3', 30, 4)")
        con.commit()
        con.close()
        ds = aa.load_dataset([str(db)], aa.load_config(None)[0])
        st = ds.lines[("asha rao", "2025")].stats
        assert st["balls_bowled"] == 33 and st["runs_conceded"] == 30 and st["wickets"] == 4

    def test_player_list_is_not_stats(self, tmp_path):
        _write_csv(tmp_path / "pool.csv", ["Player", "Role"], [["Asha Rao", "Batter"]])
        ds = aa.load_dataset([str(tmp_path)], aa.load_config(None)[0])
        assert not ds.lines
        assert any("player list" in w for w in ds.warnings)


# ---------------------------------------------------------------- ratings


class TestRatings:
    def test_recency_order_from_weights(self, league):
        cfg, _ = aa.load_config(str(league / "config.json"))
        ds = aa.load_dataset([str(league / "data")], cfg)
        assert ds.seasons == ["Season 6", "2024"]

    def test_shrinkage_stays_between_raw_and_prior(self, league):
        cfg, _ = aa.load_config(str(league / "config.json"))
        r = aa.rate_players(aa.load_dataset([str(league / "data")], cfg), cfg)
        one = r["one gamer"]
        assert one["shrunk_rate"] < one["raw_rate"]
        assert any("small sample" in n for n in one["notes"])
        # one 25-ball cameo must not outrank a two-season all-rounder
        assert r["star allrounder"]["score"] > one["score"]

    def test_roles_are_inferred(self, league):
        cfg, _ = aa.load_config(str(league / "config.json"))
        r = aa.rate_players(aa.load_dataset([str(league / "data")], cfg), cfg)
        assert r["strike bowler"]["role"] == "Bowler"
        assert r["solid batter"]["role"] == "Batter"
        assert r["star allrounder"]["role"] == "All-rounder"
        assert r["strike bowler"]["bowling_style"] == "Left-arm fast"


# ---------------------------------------------------------------- pricing


class TestBoard:
    def test_price_invariants(self, league, capsys):
        out = _run_json(capsys, ["rank"] + _flags(league))
        players = [p for p in out["players"] if p["score"] is not None]
        cap = 1000 - (3 - 1) * 50
        for p in players:
            assert 50 <= p["open"] <= p["fair"] <= p["max"] <= cap
            assert p["fair"] % 10 == 0
        fairs = [p["fair"] for p in players]  # sorted by score
        assert fairs == sorted(fairs, reverse=True)
        assert sum(fairs) <= out["money_left"]

    def test_pool_unrated_and_initials(self, league, capsys):
        pool = league / "pool.csv"
        _write_csv(pool, ["Player", "Role"], [["S. Allrounder", ""], ["Brand New", "Bowler"],
                                              ["Strike Bowler", ""]])
        out = _run_json(capsys, ["rank"] + _flags(league, pool))
        names = {p["name"]: p for p in out["players"]}
        assert "Star Allrounder" in names  # initials form matched
        assert names["Brand New"]["score"] is None
        assert names["Brand New"]["fair"] == 50 and names["Brand New"]["role"] == "Bowler"
        assert "Solid Batter" not in names  # not in today's pool
        assert any("S. Allrounder" in n for n in out["notes"])

    def test_exact_name_beats_fuzzy_claim(self, league, capsys):
        pool = league / "pool.csv"
        _write_csv(pool, ["Player"], [["Strike Bowlers"], ["Strike Bowler"]])
        out = _run_json(capsys, ["rank"] + _flags(league, pool))
        rated = [p["name"] for p in out["players"] if p["score"] is not None]
        assert rated == ["Strike Bowler"]

    def test_sale_reprices_and_advise_respects_cap(self, league, capsys):
        f = _flags(league)
        before = _run_json(capsys, ["rank"] + f)
        assert aa.main(["sold", "Star Allrounder", "900", "--team", "Rival"] + f[:4] + ["--state", f[5]]) == 0
        capsys.readouterr()
        after = _run_json(capsys, ["rank"] + f)
        assert "Star Allrounder" not in {p["name"] for p in after["players"]}
        assert after["money_left"] == before["money_left"] - 900
        assert after["slots_left"] == before["slots_left"] - 1

        aa.main(["sold", "Strike Bowler", "800", "--team", "Mine"] + f[:4] + ["--state", f[5]])
        capsys.readouterr()
        adv = _run_json(capsys, ["advise", "Solid Batter", "--bid", "150"] + f)
        assert adv["your_hard_cap"] == 1000 - 800 - 50
        assert adv["walk_away"] <= adv["your_hard_cap"]
        big = _run_json(capsys, ["advise", "Solid Batter", "--bid", "190"] + f)
        assert big["verdict"].startswith("STOP")

        assert aa.main(["undo", "--state", f[5]]) == 0
        assert len(json.loads((league / "state.json").read_text())["sales"]) == 1


# ---------------------------------------------------------------- pdf converter


CRICHEROES_TEXT = """\
                                      Evergreen Premier League 2024

                                                           BATTING LEADERBOARD

Rank   Player Name             Team Name            Batting Hand   Mat   Inns   Runs   Balls   Highest   N/O   Avg     SR       4s   6s   50s   100s

1      Mangesh                 Evergreen Legends    LHB            6     6      75     74      17        0     12.50   101.35   5    0    0     0

2      Satish Khengre Eh 908   Evergreen Strikers   RHB            7     7      68     63      16*       3     17.00   107.94   5    0    0     0

12/4/26, 9:14 AM                                                   cricheroes.com                                                         1 of 2
                                     Evergreen Premier League 2024

32   Krish Pujari              Evergreen Tigers   RHB   5    3    4      3   4*   1   2.00   133.33   1   0   0   0

33   Chetan Kadam Egh          Evergreen Tigers   RHB   5    1    2      1   2*  1   -      200.00   0   0   0   0
"""


class TestPdfConverter:
    def test_parse_layout_text(self):
        data = pdfconv.parse(CRICHEROES_TEXT)
        assert data["kind"] == "batting"
        assert pdfconv.season_from_title(data["title"]) == "2024"
        assert not data["problems"]
        assert all(len(r) == len(data["header"]) for r in data["rows"])
        assert [r[1] for r in data["rows"]] == ["Mangesh", "Satish Khengre Eh 908", "Krish Pujari",
                                                "Chetan Kadam Egh"]

    def test_single_space_repair(self):
        header = ["Rank", "Player Name", "Team Name", "Mat", "Runs"]
        assert pdfconv._repair(["7", "Asha Rao", "Team X 5", "61"], header) == ["7", "Asha Rao", "Team X", "5", "61"]

    def test_converted_csv_feeds_analyzer(self, tmp_path, monkeypatch):
        pdf = tmp_path / "a.pdf"
        pdf.write_bytes(b"%PDF-fake")
        monkeypatch.setattr(pdfconv, "pdf_text", lambda p: CRICHEROES_TEXT)
        assert pdfconv.main([str(tmp_path / "out"), str(pdf)]) == 0
        ds = aa.load_dataset([str(tmp_path / "out")], aa.load_config(None)[0])
        assert ds.seasons == ["2024"]
        assert ds.lines[("mangesh", "2024")].stats["runs"] == 75


def test_shipped_sample_data_is_clean(capsys):
    t = SKILL_DIR / "templates"
    assert aa.main(["inspect", "--data", str(t / "sample-data"), "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert not info["warnings"]
    assert len(info["seasons"]) == 3
    assert aa.main(["rank", "--data", str(t / "sample-data"), "--config", str(t / "auction_config.json"),
                    "--pool", str(t / "auction_pool.csv"), "--state", "/nonexistent/state.json"]) == 0


# ---------------------------------------------------------------- partial seasons, history, names


def test_bowling_only_season_keeps_batting_value(league):
    """A newer season with only a bowling sheet must not zero out batting."""
    _write_csv(league / "data" / "bowling_2026.csv", BOWL_HEADER, [
        ["Strike Bowler", "B", "Left-arm fast", 8, 8, "8.0", 40, 6, 2, 0, 6.67, 5.0, 8],
    ])
    cfg, _ = aa.load_config(str(league / "config.json"))
    base = aa.rate_players(aa.load_dataset([str(league / "data")], cfg), cfg)
    cfg["season_weights"] = {"2026": 0.5, "Season 6": 0.3, "2024": 0.2}
    ds = aa.load_dataset([str(league / "data")], cfg)
    r = aa.rate_players(ds, cfg)
    assert ds.seasons[0] == "2026"
    assert r["solid batter"]["bat_pm"] == pytest.approx(base["solid batter"]["bat_pm"], rel=0.01)
    assert not any("did not play" in n for n in r["solid batter"]["notes"])
    assert any("bowl data only" in w for w in ds.warnings)


def test_token_subset_beats_fuzzy():
    keys = {"satish khengre eh 908": 1, "aatish khengre": 1, "rahul patil": 1, "rahul": 1, "ca rahul gharat": 1}
    assert aa.match_name("Satish Khengre", keys) == "satish khengre eh 908"
    assert aa.match_name("Aatish", keys) == "aatish khengre"
    assert aa.match_name("Rahul", keys) == "rahul"          # exact wins
    assert aa.match_name("Gharat", keys) == "ca rahul gharat"


def test_history_shows_last_price(league, capsys):
    hist = league / "history.csv"
    _write_csv(hist, ["Year", "Team", "Player", "Price"],
               [["2025", "X", "Strike Bowler", 900], ["2026", "Y", "strike bowler", 1400]])
    out = _run_json(capsys, ["advise", "Strike Bowler", "--bid", "100", "--history", str(hist)] + _flags(league))
    assert out["last_sold"].startswith("1,400 (2026")


def test_ambiguous_short_name_is_refused_not_guessed(league, capsys):
    """'Strike' fits one stats player, but the pool also lists an unrated 'Strike Rookie'."""
    pool = league / "pool.csv"
    _write_csv(pool, ["Player"], [["Strike Bowler"], ["Strike Rookie"], ["Solid Batter"]])
    f = _flags(league, pool)
    assert aa.main(["advise", "Strike", "--bid", "100"] + f) == 1
    assert "Strike Bowler, Strike Rookie" in capsys.readouterr().out
    assert aa.main(["sold", "Strike", "100", "--team", "Mine", "--pool", str(pool)] + f[:6]) == 1
    assert not (league / "state.json").exists()
    # the full list name resolves, and the sale is recorded under it
    assert aa.main(["sold", "strike rookie", "60", "--team", "Mine", "--pool", str(pool)] + f[:6]) == 0
    assert json.loads((league / "state.json").read_text())["sales"][0]["player"] == "Strike Rookie"


def test_pool_name_with_alias_matches_sale_and_short_name(league, capsys):
    pool = league / "pool.csv"
    _write_csv(pool, ["Player"], [["Strike Bowler Full Name"], ["Solid Batter"]])
    cfg = json.loads((league / "config.json").read_text())
    cfg["aliases"] = {"Strike Bowler": "Strike Bowler Full Name"}
    (league / "config.json").write_text(json.dumps(cfg))
    f = _flags(league, pool)
    assert _run_json(capsys, ["advise", "Strike", "--bid", "60"] + f)["player"] == "Strike Bowler Full Name"
    assert aa.main(["sold", "Strike", "100", "--team", "Rival", "--pool", str(pool)] + f[:6]) == 0
    capsys.readouterr()
    assert aa.main(["advise", "Strike", "--bid", "60"] + f) == 1
    assert "already recorded as sold" in capsys.readouterr().out


def test_my_limits_replace_stats_walk_away_within_hard_cap(league, capsys):
    cfg = json.loads((league / "config.json").read_text())
    stats = _run_json(capsys, ["advise", "Star Allrounder", "--bid", "60"] + _flags(league))
    cfg["my_limits"] = {"Star": 120}
    cfg["my_max_per_player"] = 200
    (league / "config.json").write_text(json.dumps(cfg))
    own = _run_json(capsys, ["advise", "Star Allrounder", "--bid", "60"] + _flags(league))
    assert own["walk_away"] == 120 and own["walk_away_source"] == "your limit"
    assert stats["walk_away"] == min(own["stats_walk_away"], own["your_hard_cap"])
    assert _run_json(capsys, ["advise", "Star Allrounder", "--bid", "120"] + _flags(league))["verdict"].startswith("STOP")
    other = _run_json(capsys, ["advise", "Strike Bowler", "--bid", "60"] + _flags(league))
    assert other["walk_away"] <= 200
    cfg["my_limits"] = {"Star": 5000}                      # never above the hard cap
    (league / "config.json").write_text(json.dumps(cfg))
    capped = _run_json(capsys, ["advise", "Star Allrounder", "--bid", "60"] + _flags(league))
    assert capped["walk_away"] == capped["your_hard_cap"] and capped["walk_away_source"] == "your hard cap"
