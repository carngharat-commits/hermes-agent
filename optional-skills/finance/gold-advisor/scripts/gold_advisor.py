#!/usr/bin/env python3
"""Gold buy-now-or-wait advisor.

Pulls daily gold (COMEX GC=F) and USD/<currency> closes from Yahoo Finance's
public chart endpoint, computes valuation / momentum / trend signals, combines
them with a macro regime the agent supplies, and emits a staggered buy plan.

Python stdlib only. All output is JSON on stdout.

Commands:
  snapshot  Current price, local price per 10 g, indicators and buy score.
  plan      snapshot + a tranche plan for --amount over --months.

Offline / testing: --from-file data.json with
  {"gold_usd": [closes...], "fx": [closes...]}  (fx optional for USD)
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

TROY_OZ_GRAMS = 31.1035
YF_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range={range}&interval=1d"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) hermes-gold-advisor/0.1"

# Per-currency defaults. Duties change — the agent must verify the current
# rate with web_search and pass --duty when it differs.
CURRENCY_DEFAULTS = {
    "INR": {"duty": 0.15, "duty_baseline": 0.06, "gst": 0.03},
    "USD": {"duty": 0.0, "duty_baseline": None, "gst": 0.0},
}

MACRO_POINTS = {"dovish": 20.0, "neutral": 10.0, "hawkish": 0.0}


# ---------------------------------------------------------------------------
# Indicators (pure functions)
# ---------------------------------------------------------------------------


def sma(values: list[float], window: int) -> Optional[float]:
    if window <= 0 or len(values) < window:
        return None
    return sum(values[-window:]) / window


def rsi(values: list[float], period: int = 14) -> Optional[float]:
    """Wilder's RSI. Returns None when there is not enough data."""
    if len(values) <= period:
        return None
    gains, losses = [], []
    for prev, cur in zip(values[:-1], values[1:]):
        delta = cur - prev
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def drawdown_pct(values: list[float]) -> float:
    """Percent below the highest close in the series (0 at a new high)."""
    peak = max(values)
    return (peak - values[-1]) / peak * 100.0 if peak > 0 else 0.0


def range_position_pct(values: list[float]) -> float:
    """Where the last close sits in the series' low..high range (0-100)."""
    lo, hi = min(values), max(values)
    if hi == lo:
        return 50.0
    return (values[-1] - lo) / (hi - lo) * 100.0


def annualized_vol_pct(values: list[float], window: int = 20) -> Optional[float]:
    if len(values) <= window:
        return None
    rets = [math.log(b / a) for a, b in zip(values[-window - 1:-1], values[-window:]) if a > 0 and b > 0]
    if len(rets) < 2:
        return None
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252) * 100.0


def pct_change(values: list[float], lookback: int) -> Optional[float]:
    if len(values) <= lookback or values[-1 - lookback] == 0:
        return None
    return (values[-1] / values[-1 - lookback] - 1.0) * 100.0


def compute_indicators(closes: list[float]) -> dict:
    closes = [float(c) for c in closes if c is not None]
    if len(closes) < 30:
        raise ValueError(f"need at least 30 daily closes, got {len(closes)}")
    last_year = closes[-252:]
    s50, s200 = sma(closes, 50), sma(closes, 200)
    return {
        "price": closes[-1],
        "high_in_window": max(closes),
        "drawdown_from_high_pct": drawdown_pct(closes),
        "high_52w": max(last_year),
        "low_52w": min(last_year),
        "position_in_52w_range_pct": range_position_pct(last_year),
        "sma50": s50,
        "sma200": s200,
        "pct_vs_sma200": (closes[-1] / s200 - 1.0) * 100.0 if s200 else None,
        "rsi14": rsi(closes, 14),
        "vol20_annualized_pct": annualized_vol_pct(closes, 20),
        "change_1m_pct": pct_change(closes, 21),
        "change_3m_pct": pct_change(closes, 63),
        "change_1y_pct": pct_change(closes, 252),
        "observations": len(closes),
    }


# ---------------------------------------------------------------------------
# Scoring and plan
# ---------------------------------------------------------------------------


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def trend_label(ind: dict) -> str:
    price, s50, s200 = ind["price"], ind.get("sma50"), ind.get("sma200")
    if s50 is None or s200 is None:
        return "unknown"
    above = price > s200
    golden = s50 > s200
    if above and golden:
        return "uptrend"
    if not above and not golden:
        return "downtrend"
    return "mixed"


def score(ind: dict, macro: str = "neutral") -> dict:
    """Buy-now score 0-100. Higher = more attractive to deploy now.

    value    (40): drawdown from window high, 0% -> 0, >=30% -> 40
    momentum (20): RSI14, >=70 -> 0, <=30 -> 20 (oversold = cheaper entry)
    trend    (20): uptrend 20, mixed/unknown 10, downtrend 0
    macro    (20): dovish 20, neutral 10, hawkish 0 (agent-supplied)
    """
    if macro not in MACRO_POINTS:
        raise ValueError(f"macro must be one of {sorted(MACRO_POINTS)}")
    value = _clamp(ind["drawdown_from_high_pct"] / 30.0, 0.0, 1.0) * 40.0
    r = ind.get("rsi14")
    momentum = 10.0 if r is None else _clamp((70.0 - r) / 40.0, 0.0, 1.0) * 20.0
    trend = {"uptrend": 20.0, "mixed": 10.0, "unknown": 10.0, "downtrend": 0.0}[trend_label(ind)]
    macro_pts = MACRO_POINTS[macro]
    total = value + momentum + trend + macro_pts
    if total >= 65:
        verdict = "BUY_NOW"
    elif total >= 45:
        verdict = "STAGGER"
    else:
        verdict = "WAIT_ACCUMULATE_SLOWLY"
    return {
        "total": round(total, 1),
        "components": {
            "value": round(value, 1),
            "momentum": round(momentum, 1),
            "trend": round(trend, 1),
            "macro": round(macro_pts, 1),
        },
        "trend": trend_label(ind),
        "macro": macro,
        "verdict": verdict,
    }


def first_tranche_pct(total_score: float, horizon_years: float) -> float:
    if total_score >= 65:
        base = 50.0
    elif total_score >= 45:
        base = 33.0
    else:
        base = 20.0
    # Long horizons: time in market beats timing, so deploy more up front.
    if horizon_years >= 10:
        base += 10.0
    return min(base, 60.0)


def local_price_per_10g(usd_oz: float, fx: float, duty: float, gst: float = 0.0) -> float:
    return usd_oz / TROY_OZ_GRAMS * 10.0 * fx * (1.0 + duty) * (1.0 + gst)


def build_plan(
    amount: float,
    horizon_years: float,
    sc: dict,
    usd_price: float,
    months: int = 5,
    fx: Optional[float] = None,
    duty: float = 0.0,
) -> dict:
    if amount <= 0:
        raise ValueError("amount must be positive")
    if months < 1:
        raise ValueError("months must be >= 1")
    first_pct = first_tranche_pct(sc["total"], horizon_years)
    first_amt = round(amount * first_pct / 100.0, 2)
    rest = amount - first_amt
    monthly = round(rest / months, 2)
    tranches = [{"when": "now", "amount": first_amt, "pct": round(first_pct, 1)}]
    for i in range(1, months + 1):
        amt = monthly if i < months else round(amount - first_amt - monthly * (months - 1), 2)
        tranches.append({"when": f"month {i}", "amount": amt, "pct": round(amt / amount * 100.0, 1)})

    def level(drop_pct: float) -> dict:
        usd = usd_price * (1.0 - drop_pct / 100.0)
        out = {"drop_pct": drop_pct, "usd_per_oz": round(usd, 2)}
        if fx:
            out["local_per_10g"] = round(local_price_per_10g(usd, fx, duty), 0)
        return out

    warnings = []
    if horizon_years < 3:
        warnings.append(
            "Horizon under 3 years: gold has fallen 30%+ within a year (2026). "
            "Money needed soon belongs in debt/FDs, not gold."
        )
    return {
        "amount": amount,
        "horizon_years": horizon_years,
        "first_tranche_pct": round(first_pct, 1),
        "tranches": tranches,
        "dip_rules": [
            {**level(7.0), "action": "pull the next two monthly tranches forward"},
            {**level(12.0), "action": "deploy everything that remains"},
        ],
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Data fetch
# ---------------------------------------------------------------------------


def parse_chart(payload: dict) -> list[float]:
    try:
        result = payload["chart"]["result"][0]
        closes = result["indicators"]["quote"][0]["close"]
    except (KeyError, IndexError, TypeError) as exc:
        err = (payload.get("chart") or {}).get("error") if isinstance(payload, dict) else None
        raise ValueError(f"unexpected Yahoo chart payload: {err or exc}") from exc
    return [float(c) for c in closes if c is not None]


def fetch_closes(symbol: str, rng: str = "2y", retries: int = 3) -> list[float]:
    url = YF_CHART.format(symbol=urllib.parse.quote(symbol), range=rng)
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return parse_chart(json.loads(resp.read().decode("utf-8", errors="replace")))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"could not fetch {symbol}: {last_err}")


def load_series(args) -> tuple[list[float], Optional[list[float]]]:
    if args.from_file:
        with open(args.from_file, encoding="utf-8") as fh:
            data = json.load(fh)
        return [float(x) for x in data["gold_usd"]], ([float(x) for x in data["fx"]] if data.get("fx") else None)
    gold = fetch_closes("GC=F", args.range)
    fx = None if args.currency == "USD" else fetch_closes(f"{args.currency}=X", args.range)
    return gold, fx


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _round_dict(d: dict, nd: int = 2) -> dict:
    return {k: (round(v, nd) if isinstance(v, float) else v) for k, v in d.items()}


def snapshot(args) -> dict:
    gold, fx_series = load_series(args)
    ind = compute_indicators(gold)
    sc = score(ind, args.macro)
    defaults = CURRENCY_DEFAULTS.get(args.currency, {"duty": 0.0, "duty_baseline": None, "gst": 0.0})
    duty = defaults["duty"] if args.duty is None else args.duty
    gst = defaults["gst"] if args.gst is None else args.gst
    baseline = defaults["duty_baseline"] if args.duty_baseline is None else args.duty_baseline
    out: dict = {
        "as_of_unix": int(time.time()),
        "source": "file" if args.from_file else "yahoo:GC=F",
        "usd": _round_dict(ind),
        "score": sc,
    }
    if args.currency != "USD":
        if not fx_series:
            raise ValueError(f"fx series required for {args.currency}")
        fx_ind = compute_indicators(fx_series)
        fx = fx_ind["price"]
        local_series = [
            local_price_per_10g(g, f, duty) for g, f in zip(gold[-len(fx_series):], fx_series[-len(gold):])
        ]
        local_ind = compute_indicators(local_series)
        out["local"] = {
            "currency": args.currency,
            "fx_usd_to_local": round(fx, 4),
            "fx_change_1y_pct": round(fx_ind["change_1y_pct"], 2) if fx_ind["change_1y_pct"] is not None else None,
            "duty_assumed": duty,
            "per_10g_ex_gst": round(local_price_per_10g(ind["price"], fx, duty), 0),
            "per_10g_incl_gst": round(local_price_per_10g(ind["price"], fx, duty, gst), 0),
            "drawdown_from_high_pct": round(local_ind["drawdown_from_high_pct"], 2),
            "change_1y_pct": round(local_ind["change_1y_pct"], 2) if local_ind["change_1y_pct"] is not None else None,
            "note": "Estimate from international price x FX x duty; check IBJA/jeweller rate before buying.",
        }
        if baseline is not None and duty > baseline:
            out["local"]["duty_reversal_risk_pct"] = round((1.0 - (1.0 + baseline) / (1.0 + duty)) * 100.0, 2)
    return out


def main(argv: Optional[list[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Gold buy-now-or-wait advisor")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("snapshot", "plan"):
        sp = sub.add_parser(name)
        sp.add_argument("--currency", default="INR", type=str.upper)
        sp.add_argument("--macro", default="neutral", choices=sorted(MACRO_POINTS))
        sp.add_argument("--duty", type=float, default=None, help="import duty as fraction, e.g. 0.15")
        sp.add_argument("--duty-baseline", type=float, default=None, help="duty if a hike is reversed")
        sp.add_argument("--gst", type=float, default=None, help="GST/VAT as fraction, e.g. 0.03")
        sp.add_argument("--range", default="2y", choices=["1y", "2y", "5y"])
        sp.add_argument("--from-file", default=None, help="offline JSON with gold_usd and fx closes")
        if name == "plan":
            sp.add_argument("--amount", type=float, required=True)
            sp.add_argument("--horizon", type=float, required=True, help="years until the money is needed")
            sp.add_argument("--months", type=int, default=5, help="monthly tranches after the first")
    args = p.parse_args(argv)
    try:
        out = snapshot(args)
        if args.cmd == "plan":
            local = out.get("local")
            out["plan"] = build_plan(
                args.amount,
                args.horizon,
                out["score"],
                out["usd"]["price"],
                months=args.months,
                fx=local["fx_usd_to_local"] if local else None,
                duty=local["duty_assumed"] if local else 0.0,
            )
    except (RuntimeError, ValueError, OSError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 1
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
