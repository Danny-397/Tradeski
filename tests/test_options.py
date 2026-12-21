"""Tests for the options maths (tracker/options.py), the /options endpoints
and Ski's options tools.

No network: chains are built here by pricing every strike with
Black-Scholes, so the right answers are known.
"""

import datetime as dt
import json
import math
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from tracker import options as opt  # noqa: E402
from tracker import ski_tools as st  # noqa: E402

S, R, Q, SIGMA = 100.0, 0.04, 0.0, 0.25


def _expiry(days=30):
    # Days count in New York, as the code does: in the evening there, UTC is already tomorrow.
    return (dt.datetime.now(opt._ET).date() + dt.timedelta(days=days)).isoformat()


def raw_chain(days=30, sigma=SIGMA, spot=S, half_spread=0.05, oi=500, smile=None):
    """A chain in the data source's shape, every strike priced at ``sigma``,
    or at ``smile(K)`` when a volatility smile is given."""
    expiry = _expiry(days)
    T = opt.year_fraction(expiry)
    rows = {"calls": [], "puts": []}
    for i in range(25):
        K = 70.0 + 2.5 * i
        vol = smile(K) if smile else sigma
        for kind in ("call", "put"):
            p = opt.bs_price(kind, spot, K, T, R, vol, Q)
            rows[kind + "s"].append({
                "contractSymbol": f"TEST{kind[0].upper()}{K:g}", "strike": K,
                "bid": max(round(p - half_spread, 2), 0.0), "ask": round(p + half_spread, 2),
                "lastPrice": round(p, 2), "volume": 10, "openInterest": oi,
                "impliedVolatility": 0.9, "lastTradeDate": "2026-11-06 19:00:00",
            })
    return expiry, {"symbol": "TEST", "spot": spot, "dividend_yield": Q, "market_state": "REGULAR", **rows}


def chain(days=30, **kw):
    expiry, raw = raw_chain(days, **kw)
    return opt.clean_chain(raw, expiry, R)


# ── Black-Scholes ───────────────────────────────────────────

def test_black_scholes_matches_textbook_values():
    # Hull's standard example: S=K=100, T=1, r=5%, sigma=20%.
    assert opt.bs_price("call", 100, 100, 1.0, 0.05, 0.2) == pytest.approx(10.4506, abs=1e-4)
    assert opt.bs_price("put", 100, 100, 1.0, 0.05, 0.2) == pytest.approx(5.5735, abs=1e-4)


@pytest.mark.parametrize("K", [80, 100, 125])
def test_put_call_parity_with_dividends(K):
    T, r, q, sig = 0.5, 0.03, 0.02, 0.3
    c = opt.bs_price("call", S, K, T, r, sig, q)
    p = opt.bs_price("put", S, K, T, r, sig, q)
    assert c - p == pytest.approx(S * math.exp(-q * T) - K * math.exp(-r * T), abs=1e-9)


@pytest.mark.parametrize("kind", ["call", "put"])
def test_greeks_match_finite_differences(kind):
    K, T, r, sig, q, h = 105.0, 0.25, 0.04, 0.3, 0.01, 1e-3
    g = opt.greeks(kind, S, K, T, r, sig, q)
    price = lambda s=S, t=T, v=sig: opt.bs_price(kind, s, K, t, r, v, q)  # noqa: E731
    assert g["delta"] == pytest.approx((price(S + h) - price(S - h)) / (2 * h), abs=1e-5)
    assert g["gamma"] == pytest.approx((price(S + h) - 2 * price() + price(S - h)) / h ** 2, abs=1e-4)
    assert g["vega"] == pytest.approx((price(v=sig + h) - price(v=sig - h)) / (2 * h) / 100, abs=1e-6)
    one_day = 1 / 365
    assert g["theta"] == pytest.approx(price(t=T - one_day) - price(), abs=2e-4)


@pytest.mark.parametrize("kind,K,sig", [("call", 90, 0.15), ("put", 110, 0.6), ("call", 130, 1.2)])
def test_implied_vol_recovers_the_volatility_used(kind, K, sig):
    p = opt.bs_price(kind, S, K, 0.2, R, sig, Q)
    assert opt.implied_vol(p, kind, S, K, 0.2, R, Q) == pytest.approx(sig, abs=1e-5)


def test_implied_vol_rejects_prices_outside_arbitrage_bounds():
    T = 0.1
    intrinsic = S - 80 * math.exp(-R * T)
    assert opt.implied_vol(intrinsic - 0.5, "call", S, 80, T, R) is None   # below intrinsic
    assert opt.implied_vol(S + 1, "call", S, 80, T, R) is None             # above the stock
    assert opt.implied_vol(0, "put", S, 80, T, R) is None


# ── chains ──────────────────────────────────────────────────

def test_clean_chain_solves_iv_from_the_midpoint_not_the_data_source():
    c = chain()
    atm = next(x for x in c["calls"] if x["strike"] == 100)
    assert atm["iv_source"] == "mid"
    assert atm["iv"] == pytest.approx(SIGMA, abs=0.005)       # not the 0.9 the "data source" says
    assert atm["delta"] == pytest.approx(0.53, abs=0.03)
    assert c["atm_iv"] == pytest.approx(SIGMA, abs=0.005)
    assert c["expected_move"] == pytest.approx(S * SIGMA * math.sqrt(c["years"]), rel=0.02)
    assert c["dte"] == 30


def test_unquoted_contract_falls_back_to_the_data_source_iv_and_says_so():
    expiry, raw = raw_chain()
    raw["calls"][0].update(bid=0.0, ask=0.0, impliedVolatility=0.31)
    raw["calls"][1].update(bid=float("nan"), ask=None, impliedVolatility=float("nan"))
    c = opt.clean_chain(raw, expiry, R)
    first, second = c["calls"][0], c["calls"][1]
    assert first["mid"] is None and first["iv"] == 0.31 and first["iv_source"] == "data source"
    assert second["iv"] is None and second["delta"] is None and second["spread_pct"] is None


def test_year_fraction_counts_to_4pm_new_york():
    now = dt.datetime(2026, 11, 6, 21, 0, tzinfo=dt.timezone.utc)          # 4pm EST
    assert opt.year_fraction("2026-11-06", now) == pytest.approx(0.0, abs=1e-9)
    assert opt.year_fraction("2026-11-13", now) == pytest.approx(7 / 365, abs=1e-6)


def test_realized_vol_of_constant_daily_moves():
    closes = [100.0] * 5
    assert opt.realized_vol(closes, 30) is None                  # not enough data
    closes = [100.0]
    for i in range(40):
        closes.append(closes[-1] * (1.01 if i % 2 else 1 / 1.01))
    assert opt.realized_vol(closes, 30) == pytest.approx(math.log(1.01) * math.sqrt(252), rel=0.05)


# ── strategy analysis ───────────────────────────────────────

def _call(K, qty, price, iv=SIGMA):
    return {"type": "call", "qty": qty, "strike": K, "price": price, "iv": iv, "bid": price - 0.1, "ask": price + 0.1}


def _put(K, qty, price, iv=SIGMA):
    return {"type": "put", "qty": qty, "strike": K, "price": price, "iv": iv, "bid": price - 0.1, "ask": price + 0.1}


def test_long_call_payoff():
    res = opt.analyze([_call(100, 1, 3.0)], S, 30 / 365, R, sigma=SIGMA)
    assert res["net_debit"] == 300
    assert res["unlimited_profit"] and res["max_profit"] is None
    assert res["max_loss"] == -300
    assert res["breakevens"] == [103.0]
    assert res["profit_zones"] == [[103.0, None]]
    assert res["spread_cost"] == pytest.approx(10.0)            # half of a $0.20 spread x 100
    assert "above $103.00" in res["summary"]


def test_bull_call_spread_has_capped_profit_and_loss():
    legs = [_call(100, 1, 4.0), _call(110, -1, 1.0)]
    res = opt.analyze(legs, S, 30 / 365, R, sigma=SIGMA)
    assert res["net_debit"] == 300
    assert res["max_profit"] == 700 and res["max_loss"] == -300
    assert res["return_on_risk"] == pytest.approx(7 / 3, abs=1e-3)
    assert res["breakevens"] == [103.0]


def test_naked_short_call_has_unlimited_loss():
    res = opt.analyze([_call(110, -1, 1.5)], S, 30 / 365, R, sigma=SIGMA)
    assert res["unlimited_loss"] and res["max_loss"] is None
    assert res["max_profit"] == 150
    assert "unlimited loss" in res["summary"]


def test_iron_condor_profits_between_its_breakevens():
    legs = [_put(85, 1, 0.3), _put(90, -1, 1.0), _call(110, -1, 1.0), _call(115, 1, 0.3)]
    res = opt.analyze(legs, S, 30 / 365, R, sigma=SIGMA)
    assert res["net_debit"] == -140                              # a credit
    assert res["max_profit"] == 140 and res["max_loss"] == -360
    assert res["breakevens"] == [88.6, 111.4]
    assert res["profit_zones"] == [[88.6, 111.4]]
    assert "between $88.60 and $111.40" in res["summary"]


def test_straddle_profits_outside_its_breakevens():
    legs = [_call(100, 1, 3.0), _put(100, 1, 3.0)]
    res = opt.analyze(legs, S, 30 / 365, R, sigma=SIGMA)
    assert res["breakevens"] == [94.0, 106.0]
    assert res["profit_zones"] == [[0.0, 94.0], [106.0, None]]
    assert "below $94.00 or above $106.00" in res["summary"]


def test_covered_call_loss_is_bounded_by_the_stock():
    legs = [opt.stock_leg(S), _call(105, -1, 2.0)]
    res = opt.analyze(legs, S, 30 / 365, R, sigma=SIGMA)
    assert res["max_profit"] == 700                              # (105 - 100 + 2) x 100
    assert res["max_loss"] == -9800                              # stock to zero, keep the premium
    assert res["greeks"]["delta"] < 100


def test_probability_of_profit_matches_the_lognormal():
    T = 30 / 365
    res = opt.analyze([_call(100, 1, 3.0)], S, T, R, sigma=SIGMA)
    d2 = (math.log(S / 103.0) + (R - 0.5 * SIGMA ** 2) * T) / (SIGMA * math.sqrt(T))
    assert res["prob_profit"] == pytest.approx(opt.norm_cdf(d2), abs=1e-4)
    # Complementary positions: a long and a short call at the same price split the outcomes.
    short = opt.analyze([_call(100, -1, 3.0)], S, T, R, sigma=SIGMA)
    assert res["prob_profit"] + short["prob_profit"] == pytest.approx(1.0, abs=1e-6)


def test_curves_today_and_at_expiry():
    T = 30 / 365
    price = opt.bs_price("call", S, 100, T, R, SIGMA)
    res = opt.analyze([_call(100, 1, price)], S, T, R, sigma=SIGMA, days_forward=10)
    c = res["curves"]
    assert len(c["prices"]) == len(c["expiry"]) == len(c["today"]) == len(c["at_date"]) == 121
    i = min(range(len(c["prices"])), key=lambda j: abs(c["prices"][j] - S))
    assert abs(c["today"][i]) < 30                               # fairly priced: ~0 today at the spot
    assert c["at_date"][i] < c["today"][i]                       # time decay
    assert c["at_date_days"] == 10
    assert "at_date" not in opt.analyze([_call(100, 1, price)], S, T, R, days_forward=60)["curves"]


def test_analyze_rejects_empty_legs():
    with pytest.raises(ValueError):
        opt.analyze([], S, 0.1, R)


# ── presets and legs from a chain ───────────────────────────

@pytest.mark.parametrize("name", list(opt.PRESETS))
def test_every_preset_builds_and_is_sensible(name):
    c = chain()
    legs = opt.build_preset(name, c)
    res = opt.analyze(legs, c["spot"], c["years"], R, sigma=c["atm_iv"])
    assert 0 < res["prob_profit"] < 1
    assert res["breakevens"]
    if name in ("bull_call_spread", "bear_put_spread", "iron_condor"):
        assert res["max_profit"] is not None and res["max_loss"] is not None


def test_preset_strike_rules():
    c = chain()
    csp = opt.build_preset("cash_secured_put", c)
    assert len(csp) == 1 and csp[0]["qty"] == -1 and csp[0]["strike"] < S
    put = next(p for p in c["puts"] if p["strike"] == csp[0]["strike"])
    assert put["delta"] == pytest.approx(-0.30, abs=0.08)
    ic = opt.build_preset("iron_condor", c)
    strikes = [leg["strike"] for leg in ic]
    assert strikes == sorted(strikes) and [leg["qty"] for leg in ic] == [1, -1, -1, 1]
    cc = opt.build_preset("covered_call", c)
    assert cc[0]["type"] == "stock" and cc[1]["strike"] > S


def test_preset_errors():
    with pytest.raises(ValueError, match="unknown strategy"):
        opt.build_preset("yolo", chain())
    empty = {**chain(), "calls": [], "puts": []}
    with pytest.raises(ValueError, match="no quoted options"):
        opt.build_preset("long_call", empty)


def test_legs_from_request_prices_from_the_chain_and_validates():
    c = chain()
    legs = opt.legs_from_request([{"type": "call", "qty": 2, "strike": 105}, {"type": "stock", "qty": -1}], c)
    call = next(x for x in c["calls"] if x["strike"] == 105)
    assert legs[0]["price"] == call["mid"] and legs[0]["qty"] == 2
    assert legs[1] == opt.stock_leg(S, -1)
    for bad, msg in [([{"type": "call", "qty": 1, "strike": 101}], "no call at strike"),
                     ([{"type": "swap", "qty": 1, "strike": 100}], "call, put or stock"),
                     ([{"type": "put", "qty": 0, "strike": 100}], "not 0"),
                     ([{"type": "put", "qty": "x", "strike": 100}], "integer"),
                     ([{"type": "put", "qty": 1, "strike": 100}] * 7, "at most"),
                     ([], "non-empty")]:
        with pytest.raises(ValueError, match=msg):
            opt.legs_from_request(bad, c)


# ── scanner ─────────────────────────────────────────────────

def test_pick_expiry_prefers_the_target_inside_the_window():
    today = dt.date(2026, 11, 6)
    exp = ["2026-11-13", "2026-11-27", "2026-12-04", "2026-12-18", "2027-01-15"]
    assert opt.pick_expiry(exp, 20, 50, 30, today) == "2026-12-04"
    assert opt.pick_expiry(exp, 100, 200, 150, today) is None


def test_scanner_prefers_the_monthly_expiry_in_the_window():
    today = dt.date(2026, 11, 18)
    exp = ["2026-12-04", "2026-12-11", "2026-12-18", "2026-12-24", "2026-12-31", "2027-01-15"]
    assert [e for e in exp if opt.is_monthly(e)] == ["2026-12-18", "2027-01-15"]
    # 35 days out is the 12-24 weekly, but the 12-18 monthly is inside the window.
    assert opt.pick_expiry(exp, 20, 50, 35, today) == "2026-12-24"
    assert opt.scan_expiry(exp, 20, 50, 35, today) == "2026-12-18"
    # No monthly inside the window: the nearest expiry, as before.
    assert opt.scan_expiry(exp, 40, 50, 45, today) == "2026-12-31"
    assert opt.is_monthly("2025-04-17")          # Good Friday 2025: the Thursday before
    assert not opt.is_monthly("2026-12-24")


def test_scan_candidate_respects_filters():
    c = chain(half_spread=0.02)
    best = opt.scan_candidate("cash_secured_put", c, max_delta=0.30)
    assert best["strike"] < S and abs(best["delta"]) <= 0.30
    assert best["capital"] == best["strike"] * 100
    assert best["return_pct"] == pytest.approx(best["premium"] / best["capital"] * 100, abs=0.01)
    assert best["annualized_pct"] == pytest.approx(best["return_pct"] * 365 / 30, abs=0.2)
    assert 0.5 < best["prob_profit"] < 1
    # Same chance of profit as the strategy builder shows for that trade.
    built = opt.analyze([opt._leg(next(p for p in c["puts"] if p["strike"] == best["strike"]), -1)],
                        S, c["years"], R, sigma=c["atm_iv"], cdf=opt.market_cdf(c))
    assert best["prob_profit"] == built["prob_profit"] and best["prob_model"] == "smile"
    cc = opt.scan_candidate("covered_call", c, max_delta=0.30)
    assert cc["strike"] > S and cc["capital"] == S * 100
    assert opt.scan_candidate("cash_secured_put", chain(oi=5), min_oi=100) is None
    assert opt.scan_candidate("cash_secured_put", chain(half_spread=2.0), max_spread_pct=10) is None
    with pytest.raises(ValueError):
        opt.scan_candidate("naked_call", c)


# ── endpoints ───────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    sys.path.insert(0, os.path.join(ROOT, "Plotly dashboard"))
    import app
    from cache import SimpleCache
    monkeypatch.setattr(app, "_cache", SimpleCache())
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    expiries = [_expiry(d) for d in (3, 30, 60)]
    chains = {e: raw_chain(d)[1] for e, d in zip(expiries, (3, 30, 60))}
    monkeypatch.setattr(app, "get_option_expirations", lambda s: list(expiries) if s == "TEST" else [])
    monkeypatch.setattr(app, "get_option_chain", lambda s, e: chains.get(e) if s == "TEST" else None)
    monkeypatch.setattr(app, "get_eod_options", lambda s, base: None)
    monkeypatch.setattr(app, "get_eod_index", lambda base: None)
    monkeypatch.setattr(app, "get_ex_dividend", lambda s: None)
    monkeypatch.setattr(app, "_cached_bars", lambda s, p: [])
    app.app.config["TESTING"] = True
    app.limiter.enabled = False
    client = app.app.test_client()
    client.expiries = expiries
    return client


def test_expirations_endpoint(client):
    data = client.get("/options/expirations?symbol=test").get_json()
    assert [e["dte"] for e in data["expirations"]] == [3, 30, 60]
    assert data["default"] == client.expiries[1]
    assert client.get("/options/expirations").status_code == 400


def test_chain_endpoint(client):
    res = client.get(f"/options/chain?symbol=TEST&expiry={client.expiries[2]}")
    data = res.get_json()
    assert res.status_code == 200 and data["expiry"] == client.expiries[2]
    assert data["rate"] == 0.04 and "assumed" in data["rate_source"]
    assert len(data["calls"]) == 25 and data["calls"][0]["delta"] is not None
    # Unknown expiry falls back to the one nearest 20-60 days out.
    assert client.get("/options/chain?symbol=TEST&expiry=1999-01-01").get_json()["expiry"] == client.expiries[1]
    assert client.get("/options/chain?symbol=NONE").status_code == 404


def test_strategy_endpoint_preset_and_custom_legs(client):
    res = client.post("/options/strategy", json={"symbol": "TEST", "preset": "iron_condor"})
    data = res.get_json()
    assert res.status_code == 200 and len(data["legs"]) == 4 and data["max_loss"] < 0
    assert data["summary"].startswith("Collects")
    legs = [{"type": leg["type"], "qty": leg["qty"], "strike": leg["strike"]} for leg in data["legs"][:2]]
    res = client.post("/options/strategy", json={"symbol": "TEST", "expiry": data["expiry"],
                                                 "legs": legs, "days_forward": 5})
    assert res.status_code == 200 and "at_date" in res.get_json()["curves"]
    one_dollar_call = [{"type": "call", "qty": 1, "strike": 1}]
    bad = client.post("/options/strategy", json={"symbol": "TEST", "legs": one_dollar_call})
    assert bad.status_code == 400 and "no call at strike" in bad.get_json()["error"]
    assert client.post("/options/strategy", json={"symbol": "TEST", "preset": "nope"}).status_code == 400


def test_scan_endpoint(client):
    url = "/options/scan?symbols=TEST,NONE&kind=cash_secured_put&min_dte=20&max_dte=50&max_spread=25"
    data = client.get(url).get_json()
    assert [r["symbol"] for r in data["results"]] == ["TEST"]
    assert data["results"][0]["expiry"] == client.expiries[1]
    assert data["skipped"][0]["symbol"] == "NONE"
    assert client.get("/options/scan?symbols=TEST&kind=naked").status_code == 400
    assert client.get("/options/scan?kind=covered_call").status_code == 400


def _eod_file(days=(30,)):
    """A saved end-of-day file, as capture_snapshot.capture_eod_chains writes it."""
    # Saved an hour ago, so a clock measured from "now" would differ measurably.
    saved_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=1)
    out = {"symbol": "EODX", "captured_at": saved_at.isoformat(), "chains": {}}
    for d in days:
        expiry, raw = raw_chain(d)
        out["spot"], out["dividend_yield"] = raw["spot"], raw["dividend_yield"]
        out["chains"][expiry] = {"calls": opt.compact_rows(raw["calls"], raw["spot"]),
                                 "puts": opt.compact_rows(raw["puts"], raw["spot"])}
    return out


def test_compact_rows_keeps_the_band_and_the_fields_the_maths_needs():
    _, raw = raw_chain()
    rows = opt.compact_rows(raw["calls"], S, band=0.10)
    assert [r["strike"] for r in rows] == [90.0, 92.5, 95.0, 97.5, 100.0, 102.5, 105.0, 107.5, 110.0]
    assert set(rows[0]) == {"strike", "bid", "ask", "lastPrice", "volume", "openInterest", "impliedVolatility"}
    assert opt.compact_rows([{"strike": float("nan")}], S) == []


def test_eod_raw_chain_prices_the_same_as_a_live_chain():
    eod = _eod_file()
    expiry = next(iter(eod["chains"]))
    live = chain()
    saved = opt.clean_chain(opt.eod_raw_chain(eod, expiry), expiry, R)
    assert saved["atm_iv"] == pytest.approx(live["atm_iv"], abs=1e-6)
    assert opt.eod_raw_chain(eod, "1999-01-01") is None
    assert opt.eod_raw_chain({"chains": eod["chains"]}, expiry) is None    # no spot saved


def test_endpoints_fall_back_to_end_of_day_chains_when_the_live_source_is_empty(client, monkeypatch):
    import app
    eod = _eod_file(days=(10, 30))
    calls = []
    monkeypatch.setattr(app, "get_eod_options", lambda s, base: (calls.append(s), eod)[1] if s == "EODX" else None)
    monkeypatch.setattr(app, "get_eod_index", lambda base: None)
    exp = client.get("/options/expirations?symbol=EODX").get_json()
    assert [e["date"] for e in exp["expirations"]] == list(eod["chains"])
    data = client.get("/options/chain?symbol=EODX").get_json()
    assert data["source"] == "end_of_day" and data["quotes_as_of"] == eod["captured_at"]
    assert data["atm_iv"] == pytest.approx(SIGMA, abs=0.01)
    # Time to expiry runs from when the quotes were saved, not from now.
    saved = dt.datetime.fromisoformat(eod["captured_at"])
    assert data["years"] == pytest.approx(opt.year_fraction(data["expiry"], saved), abs=1e-9)
    res = client.post("/options/strategy", json={"symbol": "EODX", "preset": "iron_condor"})
    assert res.status_code == 200 and len(res.get_json()["legs"]) == 4
    assert calls == ["EODX"]                                    # the file is fetched once and cached
    assert client.get("/options/chain?symbol=TEST").get_json()["source"] == "live"
    missing = client.get("/options/chain?symbol=NOPE")
    assert missing.status_code == 404 and "not answering" in missing.get_json()["error"]


# ── Ski tools ───────────────────────────────────────────────

def _ski(options):
    return st.SkiData(bars=lambda s, p: [], fundamentals=lambda s: None, news=lambda s: [],
                      macro_history=lambda sid, n: [], holdings=lambda: [], risk=lambda raw: (None, ""),
                      options=options)


def test_ski_options_overview():
    c = {**chain(), "realized_vol_30d": 0.20}
    out = st.run_tool("get_options_overview", {"symbol": "test", "days_to_expiry": 30}, _ski(lambda s, d: c))
    assert out["symbol"] == "TEST" and out["days_to_expiry"] == 30
    assert out["atm_implied_vol_pct"] == pytest.approx(25.0, abs=0.5)
    assert out["implied_minus_realized_pct_points"] == pytest.approx(5.0, abs=0.5)
    assert out["expected_move_pct"] == pytest.approx(25 * math.sqrt(c["years"]), abs=0.3)
    assert len(out["most_open_interest_calls"]) == 3


def test_ski_strategy_tool_and_missing_data():
    c = chain()
    out = st.run_tool("analyze_option_strategy", {"symbol": "TEST", "strategy": "bull_call_spread",
                                                  "days_to_expiry": 30}, _ski(lambda s, d: c))
    assert [leg["action"] for leg in out["legs"]] == ["buy", "sell"]
    assert out["max_profit"] > 0 > out["max_loss"] and out["summary"]
    assert "curves" not in out
    none = st.run_tool("get_options_overview", {"symbol": "X", "days_to_expiry": 30}, _ski(lambda s, d: None))
    assert "error" in none
    assert "error" in st.run_tool("get_options_overview", {"symbol": "X", "days_to_expiry": 30}, _ski(None))
    with pytest.raises(ValueError):
        st.run_tool("analyze_option_strategy", {"symbol": "X", "strategy": "yolo", "days_to_expiry": 30},
                    _ski(lambda s, d: c))
    assert st.describe_call("analyze_option_strategy", {"symbol": "nvda", "strategy": "iron_condor"}) \
        == "NVDA iron condor"


# ── the Options page ───────────────────────────────────────

def _frontend(name):
    return open(os.path.join(ROOT, "frontend", name), encoding="utf-8").read()


def test_options_is_its_own_page_not_a_popup():
    index, page = _frontend("index.html"), _frontend("options.html")
    assert 'id="options-modal"' not in index and "options.js" not in index
    assert '<a class="screener-btn" id="open-options-btn" href="/options"' in index
    for pane in ("opt-pane-chain", "opt-pane-strategy", "opt-pane-scan"):
        assert f'id="{pane}"' in page
    assert 'id="opt-back" href="/app"' in page


def test_options_page_works_offline_like_the_dashboard():
    page = _frontend("options.html")
    # demo-mode.js must be synchronous and come before options.js, so its fetch wrapper is in place.
    demo, opts = page.index('<script src="demo-mode.js"></script>'), page.index('<script src="options.js" defer>')
    assert demo < opts
    assert "TRADESKI_EARLY_BANNER" in page


def test_vercel_routes_the_options_page():
    import json
    routes = json.load(open(os.path.join(ROOT, "vercel.json"), encoding="utf-8"))["routes"]
    assert {"src": "/options", "dest": "/frontend/options.html"} in routes
    # Before the catch-all, or /options would 404 as a missing file.
    assert routes.index({"src": "/options", "dest": "/frontend/options.html"}) < \
        next(i for i, r in enumerate(routes) if r.get("src") == "/(.*)" and "dest" in r)


def test_what_if_scenarios_are_exact_pnl_at_round_moves():
    T = 30 / 365
    legs = [_call(100, 1, 4.0), _call(110, -1, 1.0)]          # bull call spread, $300 debit
    res = opt.analyze(legs, S, T, R, sigma=SIGMA, days_forward=10)
    rows = {r["move_pct"]: r for r in res["scenarios"]}
    assert sorted(rows) == [-20, -10, -5, 0, 5, 10, 20]
    assert rows[-20]["price"] == 80.0 and rows[-20]["expiry"] == -300      # both calls expire worthless
    assert rows[5]["expiry"] == 200                                        # 105: (5 - 3) x 100
    assert rows[20]["expiry"] == 700                                       # capped at the 110 strike
    assert rows[0]["today"] == pytest.approx(opt.position_pnl(legs, S, T, R), abs=0.01)
    assert rows[0]["at_date"] == pytest.approx(opt.position_pnl(legs, S, T - 10 / 365, R), abs=0.01)
    assert "at_date" not in opt.analyze(legs, S, T, R, sigma=SIGMA)["scenarios"][0]


def test_next_earnings_skips_reports_that_already_happened():
    now = dt.datetime(2026, 11, 7, 15, 0, tzinfo=dt.timezone.utc)
    last, nxt = 1793653200, 1801170000                     # 2026-11-02 (past), 2027-01-28
    assert opt.next_earnings([last, nxt, nxt], True, now) == {"date": "2027-01-28", "estimated": True}
    assert opt.next_earnings([last], False, now) is None
    assert opt.next_earnings([None, "x", 0], False, now) is None


def test_chain_flags_an_expiry_that_spans_earnings():
    expiry, raw = raw_chain(30)
    soon = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=10)
    raw.update(earnings_ts=[soon.timestamp()], earnings_estimated=False)
    c = opt.clean_chain(raw, expiry, R)
    assert c["earnings"]["date"] < expiry and c["earnings_before_expiry"] is True
    raw.update(earnings_ts=[(soon + dt.timedelta(days=60)).timestamp()])
    assert opt.clean_chain(raw, expiry, R)["earnings_before_expiry"] is False
    assert opt.clean_chain(raw_chain(30)[1], expiry, R)["earnings"] is None


def test_compare_ranks_strategies_for_a_target_price():
    c = chain()
    up = opt.compare_strategies(c, target=110.0)
    assert {r["preset"] for r in up} == set(opt.PRESETS)
    winners = [r for r in up if r["pnl_at_target"] > 0]
    assert up[:len(winners)] == winners                          # money-makers at the target come first
    assert up[0]["preset"] in ("bull_call_spread", "long_call", "long_strangle", "long_straddle", "covered_call")
    assert all(r["preset"] not in ("long_put", "bear_put_spread") for r in winners)
    spread = next(r for r in up if r["preset"] == "bull_call_spread")
    assert spread["reward_risk_at_target"] == pytest.approx(spread["pnl_at_target"] / -spread["max_loss"], abs=1e-3)
    down = opt.compare_strategies(c, target=90.0)
    assert down[0]["preset"] in ("bear_put_spread", "long_put", "long_straddle", "long_strangle")
    # Without a target: just the presets asked for, in that order, with curves to overlay.
    two = opt.compare_strategies(c, ["iron_condor", "long_call", "bogus"])
    assert [r["preset"] for r in two] == ["iron_condor", "long_call"]
    assert "pnl_at_target" not in two[0] and len(two[0]["curve"]["prices"]) == 81


def test_compare_endpoint(client):
    res = client.post("/options/compare", json={"symbol": "TEST", "target": 108, "presets": ["long_call", "long_put"]})
    data = res.get_json()
    assert res.status_code == 200 and data["target"] == 108
    assert [r["preset"] for r in data["strategies"]] == ["long_call", "long_put"]
    assert data["strategies"][0]["pnl_at_target"] > 0 > data["strategies"][1]["pnl_at_target"]
    assert client.post("/options/compare", json={"symbol": "TEST", "target": "x"}).get_json()["target"] is None


def test_iv_shift_moves_values_before_expiry_only():
    T = 30 / 365
    price = opt.bs_price("call", S, 100, T, R, SIGMA)
    legs = [_call(100, 1, price)]
    base = opt.analyze(legs, S, T, R, sigma=SIGMA, days_forward=10)
    crush = opt.analyze(legs, S, T, R, sigma=SIGMA, days_forward=10, iv_shift=-10)
    assert crush["curves"]["expiry"] == base["curves"]["expiry"]            # expiry doesn't care about IV
    now = {r["move_pct"]: r for r in crush["scenarios"]}[0]
    assert now["today"] == pytest.approx(
        100 * (opt.bs_price("call", S, 100, T, R, SIGMA - 0.10) - price), abs=0.01)
    assert now["today"] < 0 and now["at_date"] < {r["move_pct"]: r for r in base["scenarios"]}[0]["at_date"]
    assert crush["iv_shift"] == -10
    # Never below 1% volatility, however big the drop.
    floor = opt.analyze(legs, S, T, R, sigma=SIGMA, iv_shift=-90)
    assert {r["move_pct"]: r for r in floor["scenarios"]}[0]["today"] == pytest.approx(
        100 * (opt.bs_price("call", S, 100, T, R, 0.01) - price), abs=0.01)


@pytest.mark.parametrize("kind", ["bull_put_spread", "bear_call_spread", "iron_condor"])
def test_scanner_spreads_risk_only_their_worst_case(kind):
    c = chain(half_spread=0.02)
    r = opt.scan_candidate(kind, c, max_delta=0.30)
    assert r and r["premium"] > 0 and r["kind"] == kind
    legs = opt.legs_from_request(r["legs"], c)
    res = opt.analyze(legs, S, c["years"], R, sigma=c["atm_iv"])
    assert r["capital"] == pytest.approx(-res["max_loss"], abs=0.01)        # capital = worst case
    assert r["premium"] == pytest.approx(-res["net_debit"], abs=0.01)       # a credit
    assert r["return_pct"] == pytest.approx(r["premium"] / r["capital"] * 100, abs=0.01)
    shorts = [leg for leg in r["legs"] if leg["qty"] < 0]
    longs = [leg for leg in r["legs"] if leg["qty"] > 0]
    assert len(shorts) == len(longs) == (2 if kind == "iron_condor" else 1)
    for sh in shorts:                                                        # protection is further out
        wing = next(lg for lg in longs if lg["type"] == sh["type"])
        assert (wing["strike"] < sh["strike"]) if sh["type"] == "put" else (wing["strike"] > sh["strike"])
    assert "/" in r["strikes"] and len(r["breakevens"]) == (2 if kind == "iron_condor" else 1)


def test_scan_endpoint_can_skip_stocks_reporting_before_expiry(client, monkeypatch):
    import app
    soon = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=5)).timestamp()
    real = app.get_option_chain
    monkeypatch.setattr(app, "get_option_chain",
                        lambda s, e: {**real(s, e), "earnings_ts": [soon]} if real(s, e) else None)
    url = "/options/scan?symbols=TEST&kind=bull_put_spread&min_dte=20&max_dte=50&max_spread=25"
    assert client.get(url).get_json()["results"][0]["earnings_before_expiry"] is True
    skipped = client.get(url + "&skip_earnings=1").get_json()
    assert skipped["results"] == [] and "earnings on" in skipped["skipped"][0]["skipped"]


def test_price_odds_match_the_lognormal_and_bound_touch():
    T = 30 / 365
    odds = opt.price_odds(110, S, T, R, 0.0, SIGMA)
    d2 = (math.log(S / 110) + (R - 0.5 * SIGMA ** 2) * T) / (SIGMA * math.sqrt(T))
    assert odds["above"] == pytest.approx(opt.norm_cdf(d2), abs=1e-4)
    assert odds["above"] + odds["below"] == pytest.approx(1.0, abs=1e-4)
    assert odds["touch"] == pytest.approx(min(1, 2 * odds["above"]), abs=1e-4)
    assert opt.price_odds(90, S, T, R, 0.0, SIGMA)["touch"] == pytest.approx(
        2 * opt.price_odds(90, S, T, R, 0.0, SIGMA)["below"], abs=1e-4)          # downside target
    assert opt.price_odds(110, S, T, R, 0.0, None) is None


def test_time_decay_series_runs_to_expiry_at_todays_price():
    T = 30 / 365
    price = opt.bs_price("call", S, 100, T, R, SIGMA)
    res = opt.analyze([_call(100, 1, price)], S, T, R, sigma=SIGMA)
    d = res["decay"]
    assert d[0]["days"] == 0 and d[-1]["days"] == 30
    assert abs(d[0]["pnl"]) < 1                                   # fairly priced: ~0 today
    assert d[-1]["pnl"] == pytest.approx(-price * 100, abs=0.01)  # at-the-money call expires worthless
    assert all(a["pnl"] >= b["pnl"] for a, b in zip(d, d[1:]))    # a bought option only decays
    short = opt.analyze([_call(100, -1, price)], S, T, R, sigma=SIGMA)["decay"]
    assert short[-1]["pnl"] == pytest.approx(price * 100, abs=0.01)   # time works for the seller


def test_held_positions_are_analysed_from_their_entry_prices(client):
    c = chain()
    call = next(x for x in c["calls"] if x["strike"] == 100)
    spec = [{"type": "call", "qty": 1, "strike": 100, "price": 1.00}]          # bought cheap
    held = opt.legs_from_request(spec, c, entry=True)
    assert held[0]["price"] == 1.00 and held[0]["iv"] == call["iv"]
    assert opt.legs_from_request(spec, c)[0]["price"] == call["mid"]           # default: today's mid
    assert opt.value_now(opt.legs_from_request(spec, c)) == pytest.approx(call["mid"] * 100, abs=0.01)
    res = client.post("/options/strategy", json={"symbol": "TEST", "expiry": client.expiries[1],
                                                 "legs": spec, "entry_prices": True}).get_json()
    assert res["net_debit"] == 100 and res["breakevens"] == [101.0]            # from the entry cost
    assert res["value_now"] > 100                                              # worth more now
    plain = client.post("/options/strategy", json={"symbol": "TEST", "expiry": client.expiries[1],
                                                   "legs": spec}).get_json()
    assert "value_now" not in plain


def test_ski_ranks_strategies_for_a_view():
    c = chain()
    out = st.run_tool("rank_option_strategies", {"symbol": "test", "target_price": 110, "days_to_expiry": 30},
                      _ski(lambda s, d: c))
    assert out["symbol"] == "TEST" and out["target_price"] == 110 and out["move_to_target_pct"] == 10.0
    assert len(out["ranked"]) == 5 and out["ranked"][0]["pnl_if_at_target"] > 0
    assert 0 < out["chance_ends_beyond_target"] < 0.5                   # a 10% move in a month is unlikely
    assert out["chance_ends_beyond_target"] < out["chance_trades_at_target_before_expiry"] <= 1
    assert out["ranked"][0]["legs"][0]["action"] in ("buy", "sell")
    with pytest.raises(ValueError):
        st.run_tool("rank_option_strategies", {"symbol": "TEST", "target_price": -1, "days_to_expiry": 30},
                    _ski(lambda s, d: c))
    label = st.describe_call("rank_option_strategies", {"symbol": "nvda", "target_price": 210.0})
    assert label == "NVDA strategies for $210"


def test_eod_expiries_keeps_each_week_through_its_last_month():
    """A weekly contract must be in the capture on every day of its last month.

    With daily SPY expiries the nearest ten reach only a few weeks out and shift
    every day; each week's last expiry within 45 days is kept on top of them.
    """
    import datetime as dt

    from tracker.options import eod_expiries

    start = dt.date(2026, 11, 13)
    daily = [(start + dt.timedelta(days=i)).isoformat() for i in range(1, 90)
             if (start + dt.timedelta(days=i)).weekday() < 5]
    target = "2026-12-18"                                   # a Friday, 35 days out
    for k in range(36):
        today = start + dt.timedelta(days=k)
        if today.weekday() >= 5:
            continue
        kept = eod_expiries([e for e in daily if e >= today.isoformat()], today=today)
        assert target in kept, today
    kept = eod_expiries(daily, today=start)
    assert kept[:10] == sorted(daily)[:10]                  # the nearest ten are still there
    assert all(dt.date.fromisoformat(e) - start <= dt.timedelta(days=75) for e in kept)


def test_eod_expiries_keeps_a_holiday_thursday():
    import datetime as dt

    from tracker.options import eod_expiries

    today = dt.date(2026, 11, 13)
    # Christmas week ends on Thursday 2026-12-24; it is that week's last expiry.
    exps = ["2026-11-20", "2026-11-27", "2026-12-04", "2026-12-11", "2026-12-18", "2026-12-23", "2026-12-24"]
    assert "2026-12-24" in eod_expiries(exps, today=today, nearest=2)
    assert "2026-12-23" not in eod_expiries(exps, today=today, nearest=2)


# ── market-implied distribution from the smile ──────────────

def _skew(K):
    """A typical equity skew: 25% at the money, higher for lower strikes."""
    return 0.25 - 0.35 * math.log(K / S)


def _true_below(x, T, smile, h=0.01):
    """P(S_T < x) straight from the put prices (Breeden-Litzenberger)."""
    put = lambda k: opt.bs_price("put", S, k, T, R, smile(k), Q)  # noqa: E731
    return math.exp(R * T) * (put(x + h) - put(x - h)) / (2 * h)


def test_flat_smile_gives_the_lognormal():
    c = chain(half_spread=0.0)          # exact quotes, one volatility
    F = opt.market_cdf(c)
    assert F.model == "smile"
    for x in (60, 80, 95, 100, 105, 120, 140):
        assert F(x) == pytest.approx(opt._prob_below(x, S, c["years"], R, Q, SIGMA), abs=0.003)


def test_smile_recovers_the_true_distribution_under_skew():
    c = chain(half_spread=0.0, smile=_skew)
    F, T = opt.market_cdf(c), c["years"]
    for x in (80, 85, 90, 95, 100, 105, 110, 115):
        assert F(x) == pytest.approx(_true_below(x, T, _skew), abs=0.006)
    # The single at-the-money volatility gets the downside tail wrong; the smile does not.
    ln = opt._prob_below(85, S, T, R, Q, c["atm_iv"])
    assert abs(F(85) - _true_below(85, T, _skew)) < abs(ln - _true_below(85, T, _skew)) / 3


def test_distribution_is_monotone_bounded_and_continuous_past_the_quotes():
    c = chain(half_spread=0.03, smile=_skew)
    F = opt.market_cdf(c)
    xs = [40 + 0.5 * i for i in range(200)]
    vals = [F(x) for x in xs]
    assert all(0.0 <= v <= 1.0 for v in vals)
    assert all(b >= a - 1e-12 for a, b in zip(vals, vals[1:]))
    lo, hi = F.strikes[0], F.strikes[-1]
    assert F(lo - 1e-6) == pytest.approx(F(lo), abs=1e-4) and F(hi + 1e-6) == pytest.approx(F(hi), abs=1e-4)
    assert F(0) == 0.0 and F(math.inf) == 1.0


def test_thin_chain_falls_back_to_the_lognormal():
    c = chain()
    c["puts"], c["calls"] = c["puts"][9:11], c["calls"][12:14]   # four quoted strikes
    F = opt.market_cdf(c)
    assert F.model == "lognormal"
    assert F(90) == pytest.approx(opt._prob_below(90, S, c["years"], R, Q, c["atm_iv"]))
    res = opt.analyze([opt._leg(c["puts"][0], -1)], S, c["years"], R, sigma=c["atm_iv"], cdf=F)
    assert res["prob_model"] == "lognormal"


def test_skew_lowers_a_short_puts_chance_of_profit_far_out():
    """Under skew the far downside is likelier than one volatility says: a far
    out-of-the-money short put loses more often."""
    c = chain(half_spread=0.0, smile=_skew)
    put = next(p for p in c["puts"] if p["strike"] == 85.0)
    legs = [opt._leg(put, -1)]
    smile = opt.analyze(legs, S, c["years"], R, sigma=c["atm_iv"], cdf=opt.market_cdf(c))
    flat = opt.analyze(legs, S, c["years"], R, sigma=c["atm_iv"])
    assert smile["prob_model"] == "smile" and flat["prob_model"] == "lognormal"
    assert smile["prob_profit"] < flat["prob_profit"]
    be = smile["breakevens"][0]
    assert smile["prob_profit"] == pytest.approx(1 - _true_below(be, c["years"], _skew), abs=0.006)


def test_price_odds_use_the_smile():
    c = chain(half_spread=0.0, smile=_skew)
    F = opt.market_cdf(c)
    odds = opt.price_odds(90, S, c["years"], R, Q, c["atm_iv"], cdf=F)
    assert odds["below"] == pytest.approx(F(90), abs=1e-4)
    assert odds["above"] == pytest.approx(1 - F(90), abs=1e-4)


# ── end-of-day coverage (options-data branch) ───────────────

def test_end_of_day_files_are_tried_in_order_and_coverage_is_named(client, monkeypatch):
    import app
    eod = _eod_file()
    tried = []

    def fake(symbol, base):
        tried.append((symbol, base))
        return eod if (symbol == "EODX" and base == "https://tradeski.dev/data/options") else None
    monkeypatch.setattr(app, "get_eod_options", fake)
    monkeypatch.setattr(app, "get_eod_index",
                        lambda base: {"symbols": {"SPY": {}, "QQQ": {}, "EODX": {}}})
    assert client.get("/options/chain?symbol=EODX").get_json()["source"] == "end_of_day"
    # The options-data branch first, then the snapshot job's files.
    assert [b for s, b in tried if s == "EODX"][:2] == [app._OPTIONS_DATA_URL, "https://tradeski.dev/data/options"]
    missing = client.get("/options/chain?symbol=ZZZZ")
    body = missing.get_json()
    assert missing.status_code == 404
    assert "3 of the most-traded" in body["error"] and "ZZZZ is not one of them" in body["error"]
    assert body["covered_symbols"] == ["EODX", "QQQ", "SPY"]


def test_capture_symbol_saves_the_backend_shape():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    expiries = [_expiry(10), _expiry(30), _expiry(200)]
    chains = {e: raw_chain(d)[1] for e, d in zip(expiries, (10, 30, 200))}
    out = cap.capture_symbol("TEST", "2026-11-18T21:40:00+00:00",
                             expirations_fn=lambda s: expiries, chain_fn=lambda s, e: chains[e],
                             exdiv_fn=lambda s: {"date": "2026-12-01", "amount": 0.5})
    assert out["ex_dividend"] == {"date": "2026-12-01", "amount": 0.5}
    assert list(out["chains"]) == expiries[:2]               # 200 days out is past the 75-day window
    assert out["spot"] == S and out["captured_at"].startswith("2026-11-18")
    assert opt.eod_raw_chain(out, expiries[0])["spot"] == S  # readable by the backend
    assert cap.capture_symbol("NONE", "x", expirations_fn=lambda s: [], chain_fn=lambda s, e: None,
                              exdiv_fn=lambda s: None) is None


def test_capture_symbol_rejects_a_chain_quoted_outside_market_hours():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    e = _expiry(30)
    _, raw = raw_chain(30)
    for r in raw["calls"] + raw["puts"]:
        r["bid"] = r["ask"] = 0.0                     # what Yahoo serves before the open
    assert cap.capture_symbol("TEST", "x", expirations_fn=lambda s: [e], chain_fn=lambda s, x: raw,
                              exdiv_fn=lambda s: None) is None
    _, raw = raw_chain(30)
    raw["calls"][12]["bid"] = None                    # Yahoo leaves some bids empty; that is not an error
    assert cap.capture_symbol("TEST", "x", expirations_fn=lambda s: [e], chain_fn=lambda s, x: raw,
                              exdiv_fn=lambda s: None) is not None


def test_price_at_a_zero_stock_price_and_a_high_iv_payoff_grid():
    # At S = 0 a call is worthless and a put is worth its discounted strike.
    assert opt.bs_price("call", 0.0, 100, 0.5, R, 0.3) == 0.0
    assert opt.bs_price("put", 0.0, 100, 0.5, R, 0.3) == pytest.approx(100 * math.exp(-R * 0.5))
    # IV high enough that the payoff grid starts at $0 (MARA, ~100% IV, 45 days) must not raise.
    leg = {"type": "put", "qty": -1, "strike": 6.0, "price": 0.6, "iv": 1.0, "bid": 0.55, "ask": 0.65}
    res = opt.analyze([leg], 6.17, 45 / 365, R, sigma=1.0, points=3)
    assert res["curves"]["prices"][0] == 0.0


def test_symbol_list_is_clean():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    syms = cap.load_symbols()
    assert len(syms) == len(set(syms)) >= 80
    assert all(s.isalnum() and s == s.upper() for s in syms)
    # Every symbol the snapshot job already saved is still covered.
    assert {"SPY", "QQQ", "AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "GOOGL", "META", "JPM", "SOFI", "RDW"} <= set(syms)


def test_nightly_job_records_iv_and_builds_the_all_symbol_scan(tmp_path):
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    eod = _eod_file(days=(10, 30, 60))  # 60 is outside the 20-50 scan window, so a monthly there cannot win
    reading, scans = cap.analyse_symbol(eod, R)
    assert reading["iv"] == pytest.approx(SIGMA, abs=0.01) and reading["dte"] in (29, 30, 31)
    assert set(scans) == set(opt.SCAN_KINDS)
    assert scans["covered_call"]["symbol"] == "EODX" and "earnings" in scans["covered_call"]
    # The test quotes are 10 cents wide, over 10% of the cheap out-of-the-money puts.
    assert scans["cash_secured_put"] == {"skipped": "nothing passes the filters"}
    scan = cap.build_scan({"EODX": scans, "NONE": {k: {"skipped": "x"} for k in opt.SCAN_KINDS}},
                          eod["captured_at"], "test")
    cc = scan["kinds"]["covered_call"]
    assert [r["symbol"] for r in cc["results"]] == ["EODX"] and cc["skipped"] == [{"symbol": "NONE", "skipped": "x"}]
    assert scan["filters"]["max_delta"] == 0.30
    # The history carries forward from the previous run.
    prev = tmp_path / "options"
    prev.mkdir()
    (prev / "iv_history.json").write_text('{"symbols": {"EODX": [["2026-11-17", 0.24, 31]]}}')
    h = cap.merge_iv(cap.load_history(str(tmp_path)), "2026-11-18", {"EODX": reading})
    assert [row[0] for row in h["symbols"]["EODX"]] == ["2026-11-17", "2026-11-18"]


def test_term_endpoint_gives_atm_iv_for_each_expiry(client):
    data = client.get("/options/term?symbol=TEST").get_json()
    assert [r["expiry"] for r in data["term"]] == client.expiries
    assert all(r["atm_iv"] == pytest.approx(SIGMA, abs=0.01) for r in data["term"])
    assert [r["dte"] for r in data["term"]] == sorted(r["dte"] for r in data["term"])
    assert client.get("/options/term?symbol=NONE").status_code == 404
    assert client.get("/options/term").status_code == 400


# ── early assignment around the ex-dividend date ────────────

def _days(n):
    return (dt.datetime.now(opt._ET).date() + dt.timedelta(days=n)).isoformat()


def test_ex_dividend_is_carried_through_the_chain():
    expiry, raw = raw_chain(30)
    raw["ex_dividend"] = {"date": _days(10), "amount": 0.5}
    c = opt.clean_chain(raw, expiry, R)
    assert c["ex_dividend"] == {"date": _days(10), "amount": 0.5} and c["ex_dividend_before_expiry"]
    raw["ex_dividend"] = {"date": _days(40), "amount": 0.5}            # after expiry
    assert not opt.clean_chain(raw, expiry, R)["ex_dividend_before_expiry"]
    raw["ex_dividend"] = {"date": _days(-3), "amount": 0.5}            # already past
    assert opt.clean_chain(raw, expiry, R)["ex_dividend"] is None


def test_short_call_assignment_risk_follows_time_value_against_the_dividend():
    exp, ex = _days(30), {"date": _days(10), "amount": 0.75}
    deep = {"type": "call", "qty": -1, "strike": 80.0, "price": 20.3, "bid": 20.2, "ask": 20.4}   # 0.30 time value
    otm = {"type": "call", "qty": -1, "strike": 110.0, "price": 0.9, "bid": 0.85, "ask": 0.95}
    rich = {"type": "call", "qty": -1, "strike": 95.0, "price": 6.5, "bid": 6.4, "ask": 6.6}     # 1.50 time value
    long_call = {"type": "call", "qty": 1, "strike": 80.0, "price": 20.3, "bid": 20.2, "ask": 20.4}
    risks = opt.assignment_risk([deep, otm, rich, long_call], S, ex, exp)
    assert [(r["strike"], r["level"]) for r in risks] == [(80.0, "likely"), (110.0, "watch"), (95.0, "watch")]
    assert risks[0]["time_value"] == pytest.approx(0.30) and risks[0]["ex_date"] == ex["date"]
    assert opt.assignment_risk([deep], S, {"date": _days(40), "amount": 0.75}, exp) == []   # ex-date after expiry
    assert opt.assignment_risk([deep], S, None, exp) == []


def test_scanner_and_builder_flag_calls_over_the_ex_date():
    expiry, raw = raw_chain(30, half_spread=0.02)
    raw["ex_dividend"] = {"date": _days(10), "amount": 0.5}
    c = opt.clean_chain(raw, expiry, R)
    cc = opt.scan_candidate("covered_call", c, max_delta=0.30)
    assert cc["ex_dividend"] == _days(10) and cc["assignment"] == "watch"    # out of the money today
    csp = opt.scan_candidate("cash_secured_put", c, max_delta=0.30)
    assert csp["assignment"] is None                                        # no short call
    legs = opt.legs_from_request([{"type": "call", "qty": -1, "strike": 80}], c)
    res = opt.analyze(legs, S, c["years"], R, sigma=c["atm_iv"], expiry=expiry, ex_dividend=c["ex_dividend"])
    assert res["assignment"][0]["level"] in ("likely", "watch") and res["assignment"][0]["strike"] == 80


def test_spreads_rank_by_return_on_risk_puts_by_annualised():
    rows = [{"return_pct": 30.0, "annualized_pct": 200.0}, {"return_pct": 25.0, "annualized_pct": 400.0}]
    assert sorted(rows, key=opt.scan_rank_key("iron_condor"))[0]["return_pct"] == 30.0
    assert sorted(rows, key=opt.scan_rank_key("cash_secured_put"))[0]["annualized_pct"] == 400.0


def test_nightly_job_skips_market_hours_and_a_close_already_published(tmp_path):
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")

    def ny(y, m, d, h, mi):
        return dt.datetime(y, m, d, h, mi, tzinfo=opt._ET)

    # The latest close: today after 16:15 on a weekday, else the weekday before.
    assert cap.session_day(ny(2026, 12, 7, 16, 52)) == dt.date(2026, 12, 7)   # Monday evening
    assert cap.session_day(ny(2026, 12, 8, 2, 18)) == dt.date(2026, 12, 7)    # small hours Tuesday
    assert cap.session_day(ny(2026, 12, 7, 8, 0)) == dt.date(2026, 12, 4)     # Monday morning: Friday
    assert cap.session_day(ny(2026, 12, 5, 20, 0)) == dt.date(2026, 12, 4)    # Saturday: Friday
    # Midday quotes are never saved as the close (the 12-02 run started at 12:04 New York).
    assert "market is open" in cap.skip_reason(ny(2026, 12, 2, 12, 4), None)
    assert "market is open" in cap.skip_reason(ny(2026, 12, 2, 12, 4), None, force=True)
    assert cap.skip_reason(ny(2026, 12, 5, 12, 0), None) is None              # Saturday noon is not open
    # Nothing published yet: capture.
    assert cap.skip_reason(ny(2026, 12, 7, 16, 52), str(tmp_path)) is None
    (tmp_path / "options").mkdir()
    index = tmp_path / "options" / "index.json"
    index.write_text('{"updated": "2026-12-04T21:55:00+00:00", "symbols": {}}')   # Friday's close
    assert cap.skip_reason(ny(2026, 12, 7, 16, 52), str(tmp_path)) is None         # Monday's is new
    assert cap.skip_reason(ny(2026, 12, 5, 21, 0), str(tmp_path)).startswith("the 2026-12-04 close")
    index.write_text('{"updated": "2026-12-07T21:55:00+00:00", "symbols": {}}')   # Monday's, published
    assert "already published" in cap.skip_reason(ny(2026, 12, 7, 18, 37), str(tmp_path))
    assert cap.skip_reason(ny(2026, 12, 7, 18, 37), str(tmp_path), force=True) is None
    index.write_text("not json")
    assert cap.skip_reason(ny(2026, 12, 7, 18, 37), str(tmp_path)) is None         # unreadable: capture


def test_nightly_job_knows_market_holidays():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    # NYSE's published calendars: a Saturday holiday closes the Friday before, a Sunday
    # one the Monday after, and New Year's Day on a Saturday (2028) closes nothing.
    assert sorted(d.isoformat() for d in cap.market_holidays(2026)) == [
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25"]
    assert sorted(d.isoformat() for d in cap.market_holidays(2027)) == [
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24"]
    assert dt.date(2028, 1, 1) not in cap.market_holidays(2028)
    assert dt.date(2027, 12, 31) not in cap.market_holidays(2027)

    def ny(y, m, d, h, mi):
        return dt.datetime(y, m, d, h, mi, tzinfo=opt._ET)

    # Thanksgiving evening's latest close is Wednesday's, so it is not saved again.
    assert cap.session_day(ny(2026, 11, 26, 18, 0)) == dt.date(2026, 11, 25)
    assert cap.session_day(ny(2026, 12, 28, 9, 0)) == dt.date(2026, 12, 24)   # Christmas Friday skipped
    assert cap.session_day(ny(2026, 11, 27, 16, 30)) == dt.date(2026, 11, 27)  # half day: still a close


def test_nightly_job_waits_for_a_close_that_is_near():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")

    def ny(y, m, d, h, mi):
        return dt.datetime(y, m, d, h, mi, tzinfo=opt._ET)

    # The 12-11 runs GitHub started at 11:31 and 13:41 New York would have waited.
    assert cap.seconds_to_close(ny(2026, 12, 11, 13, 41)) == (2 * 60 + 34) * 60
    assert cap.seconds_to_close(ny(2026, 12, 11, 11, 31)) <= cap.MAX_WAIT
    assert cap.seconds_to_close(ny(2026, 12, 11, 9, 45)) > cap.MAX_WAIT       # too early: gives up
    assert cap.seconds_to_close(ny(2026, 12, 11, 16, 20)) is None             # already closed
    assert cap.seconds_to_close(ny(2026, 12, 11, 8, 0)) is None               # not open yet
    assert cap.seconds_to_close(ny(2026, 12, 12, 13, 0)) is None              # Saturday
    assert cap.seconds_to_close(ny(2026, 12, 25, 13, 0)) is None              # Christmas


def test_iv_history_drops_repeated_closes(tmp_path):
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    rows = [["2026-11-06", 0.2648, 28], ["2026-11-07", 0.2652, 28],     # one close, two dates
            ["2026-11-25", 0.2534, 29], ["2026-11-26", 0.2579, 28],     # Thanksgiving repeat
            ["2026-11-27", 0.2222, 27], ["2026-11-30", 0.24, 31]]
    assert [r[0] for r in cap.clean_rows(rows)] == ["2026-11-06", "2026-11-25", "2026-11-27", "2026-11-30"]
    (tmp_path / "options").mkdir()
    (tmp_path / "options" / "iv_history.json").write_text(json.dumps({"symbols": {"X": rows}}))
    assert len(cap.load_history(str(tmp_path))["symbols"]["X"]) == 4


def test_iv_history_keeps_a_reading_a_week_later_with_the_same_days_to_expiry():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    # The expiry nearest 30 days rolled forward a week: both real closes are 27 days out.
    rows = [["2026-12-03", 0.1456, 28], ["2026-12-04", 0.1723, 27],
            ["2026-12-11", 0.2011, 27], ["2026-12-16", 0.2044, 30]]
    assert [r[0] for r in cap.clean_rows(rows)] == ["2026-12-03", "2026-12-04", "2026-12-11", "2026-12-16"]


def test_market_open_is_regular_weekday_hours_in_new_york():
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    cap = importlib.import_module("capture_options")
    utc = lambda *a: dt.datetime(*a, tzinfo=dt.timezone.utc)  # noqa: E731
    assert cap.market_open(utc(2026, 12, 15, 15, 43))        # 10:43 New York: the late 12-15 snapshot run
    assert not cap.market_open(utc(2026, 12, 17, 2, 2))      # 21:02 New York the evening before
    assert not cap.market_open(utc(2026, 12, 12, 15, 43))    # Saturday


def _snapshot_with(monkeypatch, tmp_path, history, chains):
    import importlib
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    snap = importlib.import_module("capture_snapshot")
    cap = importlib.import_module("capture_options")
    out = tmp_path / "iv_history.json"
    out.write_text(json.dumps(history))
    monkeypatch.setattr(snap, "IV_OUT", str(out))
    monkeypatch.setattr(snap, "OPTION_SYMS", list(chains))
    monkeypatch.setattr(cap, "session_day", lambda now: dt.date(2026, 12, 16))
    exp = {"expirations": ["2026-01-16"]}
    monkeypatch.setattr(snap, "nearest_expiry", lambda e, t: "2026-01-16")
    sym = lambda p: p.split("symbol=")[1].split("&")[0]  # noqa: E731
    monkeypatch.setattr(snap, "get_json", lambda p: exp if "expirations" in p else chains[sym(p)])
    snap.record_iv({})
    return json.loads(out.read_text())["symbols"]


def test_snapshot_rerun_fills_in_symbols_the_first_run_missed(monkeypatch, tmp_path):
    first = {"symbols": {"SPY": [["2026-12-16", 0.2044, 30]]}}
    chains = {"SPY": {"atm_iv": 0.3, "dte": 30}, "QQQ": {"atm_iv": 0.2762, "dte": 30}}
    syms = _snapshot_with(monkeypatch, tmp_path, first, chains)
    assert syms["SPY"] == [["2026-12-16", 0.2044, 30]]          # already recorded: kept
    assert syms["QQQ"] == [["2026-12-16", 0.2762, 30]]          # missed the first time: added


def test_treasury_rate_uses_cboe_when_fred_refuses(monkeypatch):
    import importlib
    import requests
    cap = importlib.import_module("capture_options")

    def get(url, **_):
        r = requests.Response()
        r.status_code = 403 if "fred" in url or down else 200
        r._content = b"<HTML>Access Denied</HTML>" if r.status_code == 403 else b"DATE,IRX\n12/18/2026,42.900000\n"
        return r
    monkeypatch.setattr(requests, "get", get)
    down = False
    rate, source = cap.treasury_rate()
    assert abs(rate - 0.0440) < 0.0001 and "Cboe" in source        # the Treasury's own figure that day: 4.42%
    down = True
    assert cap.treasury_rate()[0] == cap.DEFAULT_RATE
