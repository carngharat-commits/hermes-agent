from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

SKILL_DIR = Path(__file__).resolve().parents[2] / "optional-skills" / "finance" / "gold-advisor"
SCRIPT_PATH = SKILL_DIR / "scripts" / "gold_advisor.py"


def load_module():
    spec = importlib.util.spec_from_file_location("gold_advisor_skill", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def rally_then_crash(n_up=300, n_down=200, start=2000.0, peak=5600.0, end=3860.0):
    up = [start + (peak - start) * i / (n_up - 1) for i in range(n_up)]
    down = [peak + (end - peak) * i / n_down for i in range(1, n_down + 1)]
    return up + down


def steady_rally(n=400, start=2000.0, end=4000.0):
    return [start + (end - start) * i / (n - 1) for i in range(n)]


def run_cli(mod, argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = mod.main(argv)
    return code, json.loads(buf.getvalue())


# --- skill metadata ---------------------------------------------------------


def test_description_meets_skill_standard():
    text = (SKILL_DIR / "SKILL.md").read_text()
    m = re.search(r"^description: (.*)$", text, re.MULTILINE)
    assert m and len(m.group(1)) <= 60 and m.group(1).endswith(".")


def test_skill_references_shipped_files():
    text = (SKILL_DIR / "SKILL.md").read_text()
    for rel in re.findall(r"`(references/[\w./-]+)`", text):
        assert (SKILL_DIR / rel).is_file(), rel


# --- indicators -------------------------------------------------------------


def test_rsi_bounded_and_directional():
    mod = load_module()
    up, down = steady_rally(), list(reversed(steady_rally()))
    assert mod.rsi(up) > 70
    assert mod.rsi(down) < 30
    zigzag = [100 + (i % 2) for i in range(100)]
    assert 0 <= mod.rsi(zigzag) <= 100


def test_drawdown_zero_at_new_high_and_matches_crash():
    mod = load_module()
    assert mod.drawdown_pct(steady_rally()) == 0
    series = rally_then_crash()
    expected = (max(series) - series[-1]) / max(series) * 100
    assert mod.drawdown_pct(series) == pytest.approx(expected)


def test_indicators_need_enough_data():
    mod = load_module()
    with pytest.raises(ValueError):
        mod.compute_indicators([1.0] * 10)


# --- scoring ------------------------------------------------------------------


def test_trend_labels_follow_moving_averages():
    mod = load_module()
    assert mod.trend_label(mod.compute_indicators(steady_rally())) == "uptrend"
    assert mod.trend_label(mod.compute_indicators(rally_then_crash())) == "downtrend"


def test_score_in_range_and_macro_monotonic():
    mod = load_module()
    ind = mod.compute_indicators(rally_then_crash())
    totals = [mod.score(ind, m)["total"] for m in ("hawkish", "neutral", "dovish")]
    assert all(0 <= t <= 100 for t in totals)
    assert totals == sorted(totals) and totals[0] < totals[-1]


def test_deeper_drawdown_never_lowers_value_score():
    mod = load_module()
    shallow = mod.compute_indicators(rally_then_crash(end=5000.0))
    deep = mod.compute_indicators(rally_then_crash(end=3500.0))
    assert mod.score(deep)["components"]["value"] >= mod.score(shallow)["components"]["value"]


def test_rejects_unknown_macro():
    mod = load_module()
    with pytest.raises(ValueError):
        mod.score(mod.compute_indicators(steady_rally()), "bullish")


# --- plan -----------------------------------------------------------------------


@pytest.mark.parametrize("macro", ["hawkish", "neutral", "dovish"])
@pytest.mark.parametrize("horizon", [2, 5, 12])
def test_plan_tranches_sum_to_amount(macro, horizon):
    mod = load_module()
    ind = mod.compute_indicators(rally_then_crash())
    sc = mod.score(ind, macro)
    plan = mod.build_plan(123457.0, horizon, sc, ind["price"], months=5, fx=95.0, duty=0.15)
    assert sum(t["amount"] for t in plan["tranches"]) == pytest.approx(123457.0, abs=0.05)
    assert len(plan["tranches"]) == 6
    assert 0 < plan["first_tranche_pct"] <= 60


def test_higher_score_and_longer_horizon_deploy_more_up_front():
    mod = load_module()
    assert mod.first_tranche_pct(80, 5) > mod.first_tranche_pct(50, 5) > mod.first_tranche_pct(20, 5)
    for s in (20, 50, 80):
        assert mod.first_tranche_pct(s, 12) >= mod.first_tranche_pct(s, 5)


def test_dip_triggers_below_current_price_and_ordered():
    mod = load_module()
    ind = mod.compute_indicators(rally_then_crash())
    plan = mod.build_plan(1000.0, 10, mod.score(ind), ind["price"], fx=95.0, duty=0.15)
    levels = [r["usd_per_oz"] for r in plan["dip_rules"]]
    assert all(lv < ind["price"] for lv in levels)
    assert levels == sorted(levels, reverse=True)
    assert all("local_per_10g" in r for r in plan["dip_rules"])


def test_short_horizon_warns():
    mod = load_module()
    ind = mod.compute_indicators(rally_then_crash())
    assert mod.build_plan(1000.0, 2, mod.score(ind), ind["price"])["warnings"]
    assert not mod.build_plan(1000.0, 10, mod.score(ind), ind["price"])["warnings"]


def test_local_price_conversion_and_duty_reversal():
    mod = load_module()
    base = mod.local_price_per_10g(3110.35, 1.0, 0.0)
    assert base == pytest.approx(1000.0)
    assert mod.local_price_per_10g(3110.35, 95.0, 0.15) == pytest.approx(1000.0 * 95 * 1.15)


# --- data layer / CLI -------------------------------------------------------------


def test_parse_chart_skips_nulls_and_rejects_bad_payload():
    mod = load_module()
    payload = {"chart": {"result": [{"indicators": {"quote": [{"close": [1.0, None, 3.0]}]}}]}}
    assert mod.parse_chart(payload) == [1.0, 3.0]
    with pytest.raises(ValueError):
        mod.parse_chart({"chart": {"result": None, "error": {"code": "Not Found"}}})


def test_cli_plan_from_file_inr(tmp_path):
    mod = load_module()
    gold = rally_then_crash()
    fx = [85.0 + 10.0 * i / (len(gold) - 1) for i in range(len(gold))]
    data = tmp_path / "closes.json"
    data.write_text(json.dumps({"gold_usd": gold, "fx": fx}))
    code, out = run_cli(mod, ["plan", "--from-file", str(data), "--amount", "500000",
                              "--horizon", "12", "--macro", "hawkish"])
    assert code == 0
    local = out["local"]
    assert local["per_10g_incl_gst"] > local["per_10g_ex_gst"] > 0
    # weaker rupee cushions the local drawdown versus USD
    assert local["drawdown_from_high_pct"] < out["usd"]["drawdown_from_high_pct"]
    assert local["duty_reversal_risk_pct"] > 0
    assert out["score"]["verdict"] in {"BUY_NOW", "STAGGER", "WAIT_ACCUMULATE_SLOWLY"}
    assert sum(t["amount"] for t in out["plan"]["tranches"]) == pytest.approx(500000, abs=0.05)


def test_cli_live_path_uses_yahoo_symbols():
    mod = load_module()
    gold, fx = rally_then_crash(), [95.0] * 500
    calls = []

    def fake_fetch(symbol, rng="2y", retries=3):
        calls.append(symbol)
        return gold if symbol == "GC=F" else fx

    with patch.object(mod, "fetch_closes", side_effect=fake_fetch):
        code, out = run_cli(mod, ["snapshot", "--currency", "inr"])
    assert code == 0
    assert calls == ["GC=F", "INR=X"]
    assert out["local"]["currency"] == "INR"


def test_cli_reports_fetch_errors_as_json():
    mod = load_module()
    with patch.object(mod, "fetch_closes", side_effect=RuntimeError("blocked")):
        code, out = run_cli(mod, ["snapshot", "--currency", "USD"])
    assert code == 1 and "blocked" in out["error"]
