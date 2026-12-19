"""Portfolio risk: the Sharpe ratio uses the current fed funds rate, not a constant."""

import datetime
import math
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "Plotly dashboard")]

import app  # noqa: E402
from cache import SimpleCache  # noqa: E402


def snapshot(fed_funds):
    return {"FEDFUNDS": {"value": fed_funds}}


def bars(daily, phase=0.0):
    day, price, out = datetime.date(2025, 1, 1), 100.0, []
    for i in range(252):
        price *= 1 + daily + 0.01 * math.sin(i / 3 + phase)
        out.append({"timestamp": f"{day + datetime.timedelta(days=i)}T00:00:00", "close": price})
    return out


def test_risk_free_rate_comes_from_fed_funds(monkeypatch):
    monkeypatch.setattr(app, "_cache", SimpleCache())
    app._cache.set("macro_snapshot", snapshot(3.88), ttl=60)
    assert app._risk_free_rate() == (0.0388, "fed_funds")


def test_risk_free_rate_falls_back_when_fred_is_missing_or_nonsense(monkeypatch):
    monkeypatch.setattr(app, "_cache", SimpleCache())
    monkeypatch.delenv("FRED_API_KEY", raising=False)
    assert app._risk_free_rate() == (app.DEFAULT_RISK_FREE, "default")
    for bad in (None, float("nan"), -1, 400):
        app._cache.set("macro_snapshot", snapshot(bad), ttl=60)
        assert app._risk_free_rate() == (app.DEFAULT_RISK_FREE, "default")


def test_sharpe_moves_with_the_rate_and_reports_it(monkeypatch):
    monkeypatch.setattr(app, "_cache", SimpleCache())
    series = {"AAPL": bars(0.001), "SPY": bars(0.0005, phase=1.0)}
    monkeypatch.setattr(app, "get_ohlc_history", lambda s, p, i: series.get(s, []))
    holdings = [{"symbol": "AAPL", "market_value": 1000.0}]

    app._cache.set("macro_snapshot", snapshot(1.0), ttl=60)
    low, _ = app._compute_portfolio_risk(holdings)
    app._cache.set("macro_snapshot", snapshot(5.0), ttl=60)
    high, _ = app._compute_portfolio_risk(holdings)

    assert low["risk_free_pct"] == 1.0 and high["risk_free_pct"] == 5.0
    assert low["risk_free_source"] == "fed_funds"
    assert high["sharpe"] < low["sharpe"]  # a higher hurdle lowers excess return
    assert low["beta"] == high["beta"] and low["volatility"] == high["volatility"]


def test_price_history_no_longer_sends_an_unshown_prediction():
    with open(os.path.join(ROOT, "Plotly dashboard", "app.py"), encoding="utf-8") as fh:
        assert '"prediction"' not in fh.read()


def test_risk_lines_up_a_coin_with_stocks_by_date(monkeypatch):
    """A coin has weekend bars and stocks don't: holdings must be matched by date,
    not by counting bars back from the end."""
    monkeypatch.setattr(app, "_cache", SimpleCache())
    app._cache.set("macro_snapshot", snapshot(3.0), ttl=60)
    every_day = bars(0.001)
    weekdays = [b for b in every_day if datetime.date.fromisoformat(b["timestamp"][:10]).weekday() < 5]
    # The coin and SPY have identical prices on the days both trade, so beta is 1.
    series = {"BTC-USD": every_day, "SPY": weekdays}
    monkeypatch.setattr(app, "get_ohlc_history", lambda s, p, i: series.get(s, []))
    risk, _ = app._compute_portfolio_risk([{"symbol": "BTC-USD", "market_value": 1000.0}])
    assert risk["beta"] == 1.0


def _intraday(open_, close, high, low):
    return [{"timestamp": "2026-11-22T00:00:00", "open": open_, "high": open_, "low": open_, "close": open_},
            {"timestamp": "2026-11-22T12:00:00", "open": open_, "high": high, "low": low, "close": open_},
            {"timestamp": "2026-11-22T21:00:00", "open": close, "high": close, "low": close, "close": close}]


def test_stats_for_a_coin_cover_the_last_24_hours(monkeypatch):
    """A coin's open/high/low/change come from the last 24 hours of 5-minute bars,
    not Yahoo's calendar-day bar (which starts at midnight UTC)."""
    monkeypatch.setattr(app, "_cache", SimpleCache())
    monkeypatch.setattr(app.limiter, "enabled", False)
    daily = [{**b, "open": b["close"], "high": b["close"], "low": b["close"]} for b in bars(0.001)]

    def history(sym, period, interval):
        return _intraday(100.0, 110.0, 120.0, 90.0) if interval == "5m" else daily
    monkeypatch.setattr(app, "get_ohlc_history", history)

    coin = app.app.test_client().get("/stats?symbol=BTC-USD").get_json()
    assert coin["window"] == "24h"
    assert (coin["open"], coin["close"], coin["high"], coin["low"]) == (100.0, 110.0, 120.0, 90.0)
    assert coin["change_pct"] == 10.0
    assert coin["high_52w"] >= 120.0 and coin["low_52w"] <= 90.0

    stock = app.app.test_client().get("/stats?symbol=AAPL").get_json()
    assert stock["window"] == "day"
    assert stock["close"] == round(daily[-1]["close"], 4)


def test_stats_change_is_from_the_previous_close(monkeypatch):
    """AAPL 2026-12-18: closed 328.73, opened 331.72, closed 337.76 = +2.75%, not +1.82%."""
    monkeypatch.setattr(app, "_cache", SimpleCache())
    monkeypatch.setattr(app.limiter, "enabled", False)
    day = {"open": 331.72, "high": 338.80, "low": 326.33, "close": 337.76}
    monkeypatch.setattr(app, "get_ohlc_history", lambda *a: [{**day, "close": 328.73}, day])
    got = app.app.test_client().get("/stats?symbol=AAPL").get_json()
    assert round(got["change_pct"], 2) == 2.75
