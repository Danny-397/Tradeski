"""Options maths for the Options tab and Ski: Black-Scholes prices and Greeks,
implied volatility from market quotes, chain cleaning, strategy analysis and a
small put/call scanner.

Design rule (as in ski_tools): code computes every number. Everything here is
pure and testable without the network; fetching lives in price_fetcher.

Model limits, which the UI states next to the numbers:

- Black-Scholes prices European options. US equity options are American, so
  values are approximate where early exercise matters (deep in-the-money puts,
  calls just before an ex-dividend date).
- Probabilities are risk-neutral: what the market's prices imply, not a
  forecast of where the stock will go. With a chain they come from the
  volatility smile (``market_cdf``), so a put wing priced at a higher IV than
  the money gets its fatter tail; without one they fall back to a lognormal at
  a single volatility.
- Prices use the bid/ask midpoint. Real fills are usually worse; ``analyze``
  reports how much crossing the spread would cost.
"""

from __future__ import annotations

import datetime as _dt
import math
from typing import Iterable, Optional

MULTIPLIER = 100            # shares per contract (and per stock "lot" leg)
_SQRT2 = math.sqrt(2.0)
_SQRT2PI = math.sqrt(2.0 * math.pi)
_IV_LO, _IV_HI = 1e-4, 5.0  # implied-vol search range (0.01% .. 500%)

try:  # Windows Pythons may lack the tz database; the fallback is EST (UTC-5).
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - platform dependent
    _ET = _dt.timezone(_dt.timedelta(hours=-5))


# ─────────────────────────────────────────────────────────────
# Black-Scholes
# ─────────────────────────────────────────────────────────────

def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT2))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT2PI


def _d1_d2(S: float, K: float, T: float, r: float, sigma: float, q: float) -> tuple[float, float]:
    vt = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / vt
    return d1, d1 - vt


def _forward_bounds(kind: str, S: float, K: float, T: float, r: float, q: float) -> tuple[float, float]:
    """No-arbitrage (lower, upper) price bounds for a European option."""
    s, k = S * math.exp(-q * T), K * math.exp(-r * T)
    if kind == "call":
        return max(s - k, 0.0), s
    return max(k - s, 0.0), k


def bs_price(kind: str, S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0) -> float:
    """Black-Scholes(-Merton) price per share. kind is "call" or "put"."""
    if T <= 0:
        return max(S - K, 0.0) if kind == "call" else max(K - S, 0.0)
    if sigma <= 0 or S <= 0:      # S = 0: the payoff grid's floor for a high-IV stock; log(S/K) is undefined
        return _forward_bounds(kind, S, K, T, r, q)[0]
    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    if kind == "call":
        return S * math.exp(-q * T) * norm_cdf(d1) - K * math.exp(-r * T) * norm_cdf(d2)
    return K * math.exp(-r * T) * norm_cdf(-d2) - S * math.exp(-q * T) * norm_cdf(-d1)


def greeks(kind: str, S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0) -> dict:
    """Per-share Greeks: delta, gamma, theta per calendar day, vega per 1 vol point."""
    if T <= 0 or sigma <= 0:
        itm = (S > K) if kind == "call" else (S < K)
        return {"delta": (1.0 if itm else 0.0) * (1 if kind == "call" else -1),
                "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    eq, er = math.exp(-q * T), math.exp(-r * T)
    gamma = eq * norm_pdf(d1) / (S * sigma * math.sqrt(T))
    vega = S * eq * norm_pdf(d1) * math.sqrt(T) / 100.0
    decay = -S * eq * norm_pdf(d1) * sigma / (2.0 * math.sqrt(T))
    if kind == "call":
        delta = eq * norm_cdf(d1)
        theta = decay - r * K * er * norm_cdf(d2) + q * S * eq * norm_cdf(d1)
    else:
        delta = -eq * norm_cdf(-d1)
        theta = decay + r * K * er * norm_cdf(-d2) - q * S * eq * norm_cdf(-d1)
    return {"delta": delta, "gamma": gamma, "theta": theta / 365.0, "vega": vega}


def implied_vol(price: float, kind: str, S: float, K: float, T: float, r: float,
                q: float = 0.0) -> Optional[float]:
    """Volatility at which Black-Scholes reproduces ``price``, or None.

    None when the price is outside the no-arbitrage bounds (a stale or
    crossed quote) or would need a volatility above 500%.
    """
    if not (price > 0 and S > 0 and K > 0 and T > 0):
        return None
    lo_b, hi_b = _forward_bounds(kind, S, K, T, r, q)
    if price <= lo_b + 1e-9 or price >= hi_b:
        return None
    lo, hi = _IV_LO, _IV_HI
    if bs_price(kind, S, K, T, r, hi, q) < price:
        return None
    for _ in range(100):
        mid = 0.5 * (lo + hi)
        if bs_price(kind, S, K, T, r, mid, q) < price:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-7:
            break
    return 0.5 * (lo + hi)


# ─────────────────────────────────────────────────────────────
# Time and chains
# ─────────────────────────────────────────────────────────────

def year_fraction(expiry: str, now: Optional[_dt.datetime] = None) -> float:
    """Years from ``now`` until 4pm New York time on ``expiry`` (YYYY-MM-DD)."""
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=_dt.timezone.utc)
    d = _dt.date.fromisoformat(expiry)
    close = _dt.datetime(d.year, d.month, d.day, 16, 0, tzinfo=_ET)
    return (close - now).total_seconds() / (365.0 * 86400.0)


def days_to_expiry(expiry: str, today: Optional[_dt.date] = None) -> int:
    today = today or _dt.datetime.now(_ET).date()
    return (_dt.date.fromisoformat(expiry) - today).days


def eod_expiries(expirations: list, today: Optional[_dt.date] = None, max_dte: int = 75,
                 nearest: int = 10, weekly_dte: int = 45) -> list:
    """Which expiries the end-of-day capture saves.

    The ``nearest`` expiries within ``max_dte`` days, as before, plus the last
    expiry of every calendar week within ``weekly_dte`` days. For symbols with an
    expiry nearly every day (SPY, QQQ) the nearest ten reach only two to four
    weeks out and change from day to day, so no contract was captured on every
    day of its last month. The weekly ones are, from 45 days out to expiry, which
    is what a study that follows one option through its life needs (the
    real-quote hedging test in Danny-397/RL-for-Crypto-and-stocks-). The last
    expiry of a week rather than its Friday, so a holiday-shortened week keeps
    its Thursday expiry.
    """
    live = sorted(e for e in expirations if 0 <= days_to_expiry(e, today) <= max_dte)
    keep = set(live[:nearest])
    weeks: dict = {}
    for e in live:
        if days_to_expiry(e, today) <= weekly_dte:
            weeks[_dt.date.fromisoformat(e).isocalendar()[:2]] = e   # sorted, so the last wins
    return sorted(keep | set(weeks.values()))


def _num(x) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _r(x, digits: int = 4):
    return None if x is None else round(x, digits)


def clean_contract(row: dict, kind: str, S: float, T: float, r: float, q: float) -> dict:
    """One contract from the data source, with its own IV and Greeks.

    IV is solved from the bid/ask midpoint when both sides are quoted; the
    data source's IV is used only as a fallback (it is often stale out of
    hours) and the row says which one it is.
    """
    K = _num(row.get("strike")) or 0.0
    bid, ask = _num(row.get("bid")) or 0.0, _num(row.get("ask")) or 0.0
    mid = (bid + ask) / 2.0 if bid > 0 and ask > 0 and ask >= bid else None
    iv, source = None, None
    if mid is not None:
        iv = implied_vol(mid, kind, S, K, T, r, q)
        source = "mid" if iv is not None else None
    if iv is None:
        theirs = _num(row.get("impliedVolatility"))
        if theirs is not None and 0.01 < theirs < _IV_HI:
            iv, source = theirs, "data source"
    g = greeks(kind, S, K, T, r, iv, q) if iv else {}
    last_trade = row.get("lastTradeDate")
    return {
        "contract": row.get("contractSymbol"),
        "type": kind,
        "strike": K,
        "bid": bid or None,
        "ask": ask or None,
        "mid": _r(mid, 3),
        "last": _num(row.get("lastPrice")),
        "volume": int(_num(row.get("volume")) or 0),
        "open_interest": int(_num(row.get("openInterest")) or 0),
        "spread_pct": _r((ask - bid) / mid * 100.0, 1) if mid else None,
        "iv": _r(iv),
        "iv_source": source,
        "delta": _r(g.get("delta")),
        "gamma": _r(g.get("gamma"), 5),
        "theta": _r(g.get("theta")),
        "vega": _r(g.get("vega")),
        "itm": (S > K) if kind == "call" else (S < K),
        "last_trade": str(last_trade)[:19] if last_trade is not None else None,
    }


def next_earnings(timestamps: Iterable, estimated: bool = False,
                  now: Optional[_dt.datetime] = None) -> Optional[dict]:
    """The next earnings date from Yahoo's timestamps (epoch seconds), or None.

    Yahoo gives the last report time and an estimated window for the next one;
    only a date from today on counts, so a report that already happened is
    never shown as upcoming.
    """
    now = now or _dt.datetime.now(_dt.timezone.utc)
    today = now.astimezone(_ET).date()
    days = sorted({_dt.datetime.fromtimestamp(t, _dt.timezone.utc).astimezone(_ET).date()
                   for t in timestamps if isinstance(t, (int, float)) and t > 0})
    upcoming = [d for d in days if d >= today]
    return {"date": upcoming[0].isoformat(), "estimated": bool(estimated)} if upcoming else None


def upcoming_ex_dividend(exdiv: Optional[dict], now: Optional[_dt.datetime] = None) -> Optional[dict]:
    """``{date, amount}`` if the ex-dividend date is still ahead (New York), else None: on the
    ex-date itself the dividend has already detached, so there is nothing left to exercise for."""
    if not exdiv or not exdiv.get("date") or not exdiv.get("amount"):
        return None
    today = (now or _dt.datetime.now(_dt.timezone.utc)).astimezone(_ET).date()
    return dict(exdiv) if exdiv["date"] > today.isoformat() else None


def assignment_risk(legs: list, S: float, ex_dividend: Optional[dict], expiry: str) -> list:
    """Short calls that the ex-dividend date puts at risk of early assignment.

    A call owner gains by exercising the day before the ex-date when the
    dividend is worth more than the time value they give up. So a short call
    whose expiry spans the ex-date is "likely" to be assigned if it is in the
    money with less time value (mid minus intrinsic) than the dividend, and
    worth watching otherwise.
    """
    if not ex_dividend or not expiry or ex_dividend["date"] > expiry:
        return []
    out = []
    for leg in legs:
        if leg["type"] != "call" or leg["qty"] >= 0:
            continue
        bid, ask = leg.get("bid"), leg.get("ask")
        mid = (bid + ask) / 2.0 if bid and ask else leg["price"]
        intrinsic = max(S - leg["strike"], 0.0)
        time_value = max(mid - intrinsic, 0.0)
        likely = intrinsic > 0 and time_value < ex_dividend["amount"]
        out.append({"strike": leg["strike"], "qty": leg["qty"], "time_value": round(time_value, 2),
                    "dividend": ex_dividend["amount"], "ex_date": ex_dividend["date"],
                    "level": "likely" if likely else "watch"})
    return out


def clean_chain(raw: dict, expiry: str, r: float, now: Optional[_dt.datetime] = None) -> dict:
    """Turn a raw chain (see price_fetcher.get_option_chain) into the API shape."""
    S = float(raw["spot"])
    q = float(raw.get("dividend_yield") or 0.0)
    T = max(year_fraction(expiry, now), 1.0 / (365 * 24))   # at least an hour
    calls = sorted((clean_contract(c, "call", S, T, r, q) for c in raw.get("calls", [])),
                   key=lambda c: c["strike"])
    puts = sorted((clean_contract(p, "put", S, T, r, q) for p in raw.get("puts", [])),
                  key=lambda c: c["strike"])
    atm = atm_iv(calls, puts, S)
    earnings = next_earnings(raw.get("earnings_ts") or [], raw.get("earnings_estimated", False), now)
    exdiv = upcoming_ex_dividend(raw.get("ex_dividend"), now)
    return {
        "symbol": raw.get("symbol"),
        "expiry": expiry,
        "spot": S,
        "dividend_yield": q,
        "rate": r,
        "years": T,
        "dte": days_to_expiry(expiry),
        "market_state": raw.get("market_state"),
        "earnings": earnings,
        "earnings_before_expiry": bool(earnings and earnings["date"] <= expiry),
        "ex_dividend": exdiv,
        "ex_dividend_before_expiry": bool(exdiv and exdiv["date"] <= expiry),
        "atm_iv": _r(atm),
        "expected_move": _r(S * atm * math.sqrt(T), 2) if atm else None,
        "calls": calls,
        "puts": puts,
        "put_call_volume": _ratio(sum(p["volume"] for p in puts), sum(c["volume"] for c in calls)),
        "put_call_oi": _ratio(sum(p["open_interest"] for p in puts), sum(c["open_interest"] for c in calls)),
    }


def _ratio(a: float, b: float) -> Optional[float]:
    return round(a / b, 2) if b else None


def atm_iv(calls: list, puts: list, S: float) -> Optional[float]:
    """Average IV of the call and put at the strike nearest the spot."""
    ivs = []
    for side in (calls, puts):
        quoted = [c for c in side if c.get("iv")]
        if quoted:
            ivs.append(min(quoted, key=lambda c: abs(c["strike"] - S))["iv"])
    return sum(ivs) / len(ivs) if ivs else None


def realized_vol(closes: Iterable[float], window: int = 30) -> Optional[float]:
    """Annualised close-to-close volatility over the last ``window`` returns."""
    c = [float(x) for x in closes if x]
    if len(c) < window + 1:
        return None
    rets = [math.log(c[i] / c[i - 1]) for i in range(len(c) - window, len(c))]
    m = sum(rets) / len(rets)
    var = sum((x - m) ** 2 for x in rets) / (len(rets) - 1)
    return math.sqrt(var) * math.sqrt(252.0)


# ─────────────────────────────────────────────────────────────
# End-of-day chains (the fallback when the live source refuses the server)
# ─────────────────────────────────────────────────────────────
# Yahoo serves option chains to GitHub's runners but not to Render, so the
# snapshot workflow saves each day's closing chains as static files and the
# backend falls back to them. Rows keep the data source's column names, so
# clean_contract reads them unchanged.

_EOD_FIELDS = ("strike", "bid", "ask", "lastPrice", "volume", "openInterest", "impliedVolatility")


def compact_rows(rows: list, spot: float, band: float = 0.30) -> list:
    """Rows within ``band`` of the spot, keeping only the fields the maths uses."""
    out = []
    for row in rows:
        k = _num(row.get("strike"))
        if k is None or abs(k / spot - 1) > band + 1e-9:
            continue
        out.append({f: _num(row.get(f)) for f in _EOD_FIELDS})
    return out


ARCHIVE_BAND = 0.20       # strikes kept in the archive: within 20% of the spot


def archive_entry(eod: dict, band: float = ARCHIVE_BAND) -> dict:
    """One symbol's saved end-of-day file, cut down for the long-term archive.

    Rows become [strike, bid, ask, volume, open interest] within ``band`` of the spot;
    implied volatilities are left out (a reader inverts its own from the quotes).
    """
    spot = float(eod["spot"])

    def rows(side):
        out = []
        for r in side or []:
            k = r.get("strike")
            if k is None or abs(k / spot - 1) > band + 1e-9:
                continue
            out.append([k, r.get("bid"), r.get("ask"), r.get("volume"), r.get("openInterest")])
        return out
    return {"spot": spot, "dividend_yield": eod.get("dividend_yield") or 0.0,
            "earnings_ts": eod.get("earnings_ts") or [],
            "expiries": {e: {"calls": rows(c.get("calls")), "puts": rows(c.get("puts"))}
                         for e, c in sorted((eod.get("chains") or {}).items())}}


def archive_day(eods: list, captured_at: str) -> dict:
    """A day's archive file: every symbol's chains, dated by the US trading day.

    The capture runs after the 16:00 ET close and GitHub may start it hours late, past
    midnight UTC; five hours back from UTC gives the trading day from 20:00 to 04:59 UTC.
    """
    import datetime as dt
    t = dt.datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
    day = (t.astimezone(dt.timezone.utc) - dt.timedelta(hours=5)).date().isoformat()
    return {"date": day, "captured_at": captured_at,
            "symbols": {e["symbol"]: archive_entry(e) for e in eods if e.get("chains") and e.get("spot")}}


def eod_raw_chain(eod: dict, expiry: str) -> Optional[dict]:
    """One expiry from a saved end-of-day file, in get_option_chain's raw shape."""
    chain = (eod.get("chains") or {}).get(expiry)
    if not chain or not eod.get("spot"):
        return None
    return {"symbol": eod.get("symbol"), "spot": float(eod["spot"]),
            "dividend_yield": float(eod.get("dividend_yield") or 0.0), "market_state": "CLOSED",
            "earnings_ts": eod.get("earnings_ts") or [], "earnings_estimated": eod.get("earnings_estimated", False),
            "ex_dividend": eod.get("ex_dividend"),
            "calls": chain.get("calls", []), "puts": chain.get("puts", [])}


# ─────────────────────────────────────────────────────────────
# Strategies
# ─────────────────────────────────────────────────────────────
# A leg is {"type": "call"|"put"|"stock", "qty": int, "strike": float,
#           "price": float per share, "iv": float, "bid": .., "ask": ..}.
# qty > 0 is long, < 0 short. One unit is one contract, or 100 shares for stock.

PRESETS = {
    "long_call": "Long call",
    "long_put": "Long put",
    "covered_call": "Covered call",
    "cash_secured_put": "Cash-secured put",
    "bull_call_spread": "Bull call spread",
    "bear_put_spread": "Bear put spread",
    "long_straddle": "Long straddle",
    "long_strangle": "Long strangle",
    "iron_condor": "Iron condor",
}


SCENARIO_MOVES = (-20, -10, -5, 0, 5, 10, 20)   # % moves in the stock for the "what if" table


def _leg_value(leg: dict, x: float, T: float, r: float, q: float) -> float:
    if leg["type"] == "stock":
        return x
    if T <= 0 or not leg.get("iv"):
        return bs_price(leg["type"], x, leg["strike"], 0.0, r, 0.0, q)
    return bs_price(leg["type"], x, leg["strike"], T, r, leg["iv"], q)


def position_pnl(legs: list, x: float, T: float = 0.0, r: float = 0.0, q: float = 0.0) -> float:
    """P/L in dollars if the stock is at ``x`` with ``T`` years left (0 = expiry)."""
    return sum(leg["qty"] * MULTIPLIER * (_leg_value(leg, x, T, r, q) - leg["price"]) for leg in legs)


def _kinks(legs: list) -> list:
    return sorted({0.0} | {float(leg["strike"]) for leg in legs if leg["type"] != "stock"})


def _upside_slope(legs: list) -> float:
    """dP/L / dprice far above every strike, at expiry."""
    return sum(leg["qty"] * MULTIPLIER for leg in legs if leg["type"] in ("call", "stock"))


def breakevens(legs: list) -> list:
    """Stock prices at expiry where P/L is exactly zero (the payoff is piecewise linear)."""
    pts = _kinks(legs)
    vals = [position_pnl(legs, p) for p in pts]
    out = []
    for (a, va), (b, vb) in zip(zip(pts, vals), zip(pts[1:], vals[1:])):
        if va == 0 and a > 0:
            out.append(a)
        elif va * vb < 0:
            out.append(a + (b - a) * va / (va - vb))
    last, vlast = pts[-1], vals[-1]
    slope = _upside_slope(legs)
    if vlast == 0 and last > 0:
        out.append(last)
    elif slope and vlast * slope < 0:
        out.append(last - vlast / slope)
    return sorted({round(b, 2) for b in out})


def _prob_below(x: float, S: float, T: float, r: float, q: float, sigma: float) -> float:
    if x <= 0:
        return 0.0
    if math.isinf(x):
        return 1.0
    z = (math.log(x / S) - (r - q - 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
    return norm_cdf(z)


# ─────────────────────────────────────────────────────────────
# Market-implied distribution from the volatility smile
# ─────────────────────────────────────────────────────────────
#
# The chance the stock ends below K is e^{rT} times the slope of put prices
# across strikes (Breeden-Litzenberger). Differentiating Black-Scholes with
# each strike's own IV, sigma(K), gives
#
#     P(S_T < K) = N(-d2(sigma(K))) + e^{rT} * vega(K) * dsigma/dK
#
# The first term alone is a lognormal at that strike's IV; the second is the
# skew correction. With the usual equity skew (dsigma/dK < 0) it moves
# probability out of the middle and into the downside tail, which a single
# at-the-money volatility misses. A local linear fit smooths quote noise, and a
# monotone fit stops the distribution from ever going backwards.

SMILE_MIN_POINTS = 5        # fewer quoted out-of-the-money strikes: use the lognormal
SMILE_MAX_SPREAD = 50.0     # ignore quotes whose spread is over 50% of the mid
_SMILE_WINDOW = 0.03        # local fit uses strikes within 3% of the stock price


def _smile_points(chain: dict) -> list:
    """(strike, IV) for quoted out-of-the-money options: puts below the stock, calls at or above."""
    S = chain["spot"]
    pts = {}
    for side, below in ((chain.get("puts") or [], True), (chain.get("calls") or [], False)):
        for c in side:
            K, iv = c.get("strike"), c.get("iv")
            if not (K and iv and c.get("mid") and c.get("bid")):
                continue
            if c.get("spread_pct") is not None and c["spread_pct"] > SMILE_MAX_SPREAD:
                continue
            if (K < S) == below:
                pts[float(K)] = float(iv)
    return sorted(pts.items())


def _local_fit(pts: list, i: int, h: float) -> tuple:
    """(level, slope) of a least-squares line through the points within h of pts[i]."""
    K0 = pts[i][0]
    near = [(k, v) for k, v in pts if abs(k - K0) <= h]
    if len(near) < 3:                       # widen to the three nearest strikes
        near = sorted(pts, key=lambda p: abs(p[0] - K0))[:3]
    n = len(near)
    mk = sum(k for k, _ in near) / n
    mv = sum(v for _, v in near) / n
    var = sum((k - mk) ** 2 for k, _ in near)
    slope = sum((k - mk) * (v - mv) for k, v in near) / var if var > 0 else 0.0
    return mv + slope * (K0 - mk), slope


def _monotone(values: list) -> list:
    """Closest non-decreasing sequence in least squares (pool adjacent violators)."""
    blocks = []                             # [mean, count]
    for v in values:
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, n2 = blocks.pop()
            v1, n1 = blocks.pop()
            blocks.append([(v1 * n1 + v2 * n2) / (n1 + n2), n1 + n2])
    out = []
    for v, n in blocks:
        out.extend([v] * n)
    return out


class MarketCDF:
    """P(S_T < x) implied by one expiry's option prices; call it with a price.

    ``model`` is "smile" when built from the chain's quotes, "lognormal" when
    the chain was too thin and the single volatility ``sigma`` is used instead.
    """

    def __init__(self, S: float, T: float, r: float, q: float, sigma: Optional[float],
                 points: Optional[list] = None):
        self.S, self.T, self.r, self.q, self.sigma = S, T, r, q, sigma
        self.strikes, self.cdf, self.ivs = [], [], []
        self.model = "lognormal"
        if points and len(points) >= SMILE_MIN_POINTS and T > 0:
            self._build(points)

    def _build(self, pts: list) -> None:
        S, T, r, q = self.S, self.T, self.r, self.q
        h = _SMILE_WINDOW * S
        raw, ivs = [], []
        for i, (K, _) in enumerate(pts):
            iv, slope = _local_fit(pts, i, h)
            iv = min(max(iv, 0.01), _IV_HI)
            d1, d2 = _d1_d2(S, K, T, r, iv, q)
            vega = S * math.exp(-q * T) * norm_pdf(d1) * math.sqrt(T)
            raw.append(norm_cdf(-d2) + math.exp(r * T) * vega * slope)
            ivs.append(iv)
        self.strikes = [p[0] for p in pts]
        self.cdf = [min(max(v, 0.0), 1.0) for v in _monotone(raw)]
        self.ivs = ivs
        self.model = "smile"

    def _lognormal(self, x: float, sigma: float) -> float:
        return _prob_below(x, self.S, self.T, self.r, self.q, sigma)

    def __call__(self, x: float) -> float:
        if x <= 0:
            return 0.0
        if math.isinf(x):
            return 1.0
        if self.model != "smile":
            return self._lognormal(x, self.sigma) if self.sigma else float("nan")
        Ks, F = self.strikes, self.cdf
        if x <= Ks[0]:      # below the quoted strikes: lognormal tail at the wing IV, joined continuously
            ln0 = self._lognormal(Ks[0], self.ivs[0])
            return F[0] * self._lognormal(x, self.ivs[0]) / ln0 if ln0 > 0 else 0.0
        if x >= Ks[-1]:     # above them: the same on the upside
            ln0 = self._lognormal(Ks[-1], self.ivs[-1])
            if ln0 >= 1:
                return 1.0
            return 1.0 - (1.0 - F[-1]) * (1.0 - self._lognormal(x, self.ivs[-1])) / (1.0 - ln0)
        j = next(i for i in range(1, len(Ks)) if Ks[i] >= x)
        w = (x - Ks[j - 1]) / (Ks[j] - Ks[j - 1])
        return F[j - 1] + w * (F[j] - F[j - 1])


def market_cdf(chain: dict) -> MarketCDF:
    """The market-implied distribution for a cleaned chain (see clean_chain)."""
    return MarketCDF(chain["spot"], chain["years"], chain["rate"], chain.get("dividend_yield") or 0.0,
                     chain.get("atm_iv"), _smile_points(chain))


def _uses_smile(cdf: Optional[MarketCDF]) -> bool:
    return cdf is not None and cdf.model == "smile"


def price_odds(x: float, S: float, T: float, r: float, q: float, sigma: Optional[float],
               cdf: Optional[MarketCDF] = None) -> Optional[dict]:
    """What option prices imply about the stock reaching ``x`` by expiry.

    ``above``/``below``: chance it ends above or below x, from the chain's
    smile (``cdf``) when given, else a lognormal at ``sigma``; both use
    risk-neutral drift. ``touch``: chance it trades at x at some point before
    expiry, from the reflection principle (about twice the chance of ending
    beyond it), so an approximation.
    """
    if T <= 0 or x <= 0 or not (sigma or _uses_smile(cdf)):
        return None
    below = cdf(x) if _uses_smile(cdf) else _prob_below(x, S, T, r, q, sigma)
    beyond = 1 - below if x >= S else below
    return {"above": round(1 - below, 4), "below": round(below, 4), "touch": round(min(1.0, 2 * beyond), 4)}


def profit_zones(legs: list) -> list:
    """Price intervals [(lo, hi), ...] where P/L at expiry is positive (hi may be inf)."""
    edges = sorted(set(_kinks(legs)) | set(breakevens(legs)))
    edges.append(math.inf)
    zones = []
    for a, b in zip(edges, edges[1:]):
        probe = a + 1.0 if math.isinf(b) else (a + b) / 2.0
        if position_pnl(legs, probe) > 1e-9:
            if zones and abs(zones[-1][1] - a) < 1e-9:
                zones[-1] = (zones[-1][0], b)
            else:
                zones.append((a, b))
    return zones


def prob_of_profit(legs: list, S: float, T: float, r: float, q: float, sigma: Optional[float],
                   cdf: Optional[MarketCDF] = None) -> Optional[float]:
    """Chance the position is profitable at expiry under the market-implied
    distribution: the chain's smile (``cdf``) when given, else a lognormal at ``sigma``."""
    if T <= 0:
        return None
    if _uses_smile(cdf):
        F = cdf
    elif sigma:
        def F(x):
            return _prob_below(x, S, T, r, q, sigma)
    else:
        return None
    return min(max(sum(F(b) - F(a) for a, b in profit_zones(legs)), 0.0), 1.0)


def _money(x: float) -> str:
    # Half-up rounding, as the browser's number formatting does, so the
    # summary sentence and the stat tiles show the same whole-dollar figure.
    return f"${math.floor(abs(x) + 0.5):,}" if abs(x) >= 100 else f"${abs(x):,.2f}"


def _describe_zones(zones: list, symbol: str) -> str:
    parts = []
    for a, b in zones:
        if a <= 0 and math.isinf(b):
            parts.append("at any price")
        elif a <= 0:
            parts.append(f"below ${b:,.2f}")
        elif math.isinf(b):
            parts.append(f"above ${a:,.2f}")
        else:
            parts.append(f"between ${a:,.2f} and ${b:,.2f}")
    return f"{symbol} closes " + " or ".join(parts) if parts else ""


def analyze(legs: list, S: float, T: float, r: float, q: float = 0.0, sigma: Optional[float] = None,
            symbol: str = "the stock", expiry: str = "", days_forward: Optional[float] = None,
            points: int = 121, iv_shift: float = 0.0, cdf: Optional[MarketCDF] = None,
            ex_dividend: Optional[dict] = None) -> dict:
    """Everything the strategy builder shows for one set of legs.

    ``iv_shift`` (volatility points, e.g. -10) moves every option's implied
    volatility for the values before expiry: "what if IV drops 10 points
    after earnings?". The at-expiry payoff does not depend on volatility.
    """
    shifted = [dict(leg, iv=max(leg["iv"] + iv_shift / 100.0, 0.01)) if leg.get("iv") else leg
               for leg in legs] if iv_shift else legs
    if not legs:
        raise ValueError("add at least one leg")
    debit = sum(leg["qty"] * MULTIPLIER * leg["price"] for leg in legs)
    pts = _kinks(legs)
    vals = [position_pnl(legs, p) for p in pts]
    slope = _upside_slope(legs)
    max_profit = None if slope > 1e-9 else max(vals)
    max_loss = None if slope < -1e-9 else min(vals)
    bes = breakevens(legs)
    zones = profit_zones(legs)
    pop = prob_of_profit(legs, S, T, r, q, sigma, cdf)
    spread_cost = sum(abs(leg["qty"]) * MULTIPLIER * (leg["ask"] - leg["bid"]) / 2.0
                      for leg in legs if leg["type"] != "stock" and leg.get("bid") and leg.get("ask"))

    net = {"delta": 0.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}
    for leg in legs:
        if leg["type"] == "stock":
            net["delta"] += leg["qty"] * MULTIPLIER
        elif leg.get("iv"):
            g = greeks(leg["type"], S, leg["strike"], T, r, leg["iv"], q)
            for k in net:
                net[k] += leg["qty"] * MULTIPLIER * g[k]

    strikes = [leg["strike"] for leg in legs if leg["type"] != "stock"] or [S]
    width = max(3.0 * (sigma or 0.3) * math.sqrt(max(T, 1 / 365)), 0.15)
    lo = max(0.0, min(S * (1 - width), min(strikes) * 0.9))
    hi = max(S * (1 + width), max(strikes) * 1.1)
    grid = [lo + (hi - lo) * i / (points - 1) for i in range(points)]
    curves = {
        "prices": [round(x, 2) for x in grid],
        "expiry": [round(position_pnl(legs, x), 2) for x in grid],
        "today": [round(position_pnl(shifted, x, T, r, q), 2) for x in grid],
    }
    if days_forward is not None and 0 < days_forward < T * 365:
        t_left = T - days_forward / 365.0
        curves["at_date"] = [round(position_pnl(shifted, x, t_left, r, q), 2) for x in grid]
        curves["at_date_days"] = days_forward

    # "What if the stock moves X%?": exact P/L at a few round moves, plus the
    # break-evens, for the table under the chart (easier to read than a curve).
    t_at = T - days_forward / 365.0 if "at_date" in curves else None
    scenarios = []
    for move in SCENARIO_MOVES:
        x = S * (1 + move / 100.0)
        row = {"move_pct": move, "price": round(x, 2), "expiry": round(position_pnl(legs, x), 2),
               "today": round(position_pnl(shifted, x, T, r, q), 2)}
        if t_at is not None:
            row["at_date"] = round(position_pnl(shifted, x, t_at, r, q), 2)
        scenarios.append(row)

    # Time decay: the position's P/L each day if the stock stays where it is.
    days_left = max(int(round(T * 365)), 1)
    step = max(1, days_left // 60)
    decay = [{"days": d, "pnl": round(position_pnl(shifted, S, max(T - d / 365.0, 0.0), r, q), 2)}
             for d in list(range(0, days_left, step)) + [days_left]]

    when = f" on {expiry}" if expiry else " at expiry"
    lines = [f"{'Costs' if debit > 0 else 'Collects'} {_money(debit)} up front (at mid prices)."]
    if zones:
        lines.append(f"Makes money if {_describe_zones(zones, symbol)}{when}.")
    else:
        lines.append(f"Does not make money at any price{when}.")
    lines.append("Best case: unlimited." if max_profit is None else
                 f"Best case: {'+' if max_profit >= 0 else '-'}{_money(max_profit)}.")
    lines.append("Worst case: unlimited loss." if max_loss is None else
                 f"Worst case: {'lose ' if max_loss < 0 else '+'}{_money(max_loss)}.")
    if pop is not None:
        lines.append(f"Market-implied chance of profit: {pop * 100:.0f}%.")

    return {
        "legs": legs,
        "net_debit": round(debit, 2),
        "max_profit": None if max_profit is None else round(max_profit, 2),
        "max_loss": None if max_loss is None else round(max_loss, 2),
        "unlimited_profit": max_profit is None,
        "unlimited_loss": max_loss is None,
        "breakevens": bes,
        "profit_zones": [[round(a, 2), None if math.isinf(b) else round(b, 2)] for a, b in zones],
        "prob_profit": None if pop is None else round(pop, 4),
        "prob_model": None if pop is None else ("smile" if _uses_smile(cdf) else "lognormal"),
        "assignment": assignment_risk(legs, S, ex_dividend, expiry),
        "return_on_risk": (round(max_profit / -max_loss, 4)
                           if max_profit is not None and max_loss is not None and max_loss < 0 else None),
        "spread_cost": round(spread_cost, 2),
        "greeks": {k: round(v, 4) for k, v in net.items()},
        "curves": curves,
        "scenarios": scenarios,
        "iv_shift": iv_shift,
        "decay": decay,
        "summary": " ".join(lines),
    }


# ─────────────────────────────────────────────────────────────
# Building legs from a chain
# ─────────────────────────────────────────────────────────────

def _quoted(contracts: list) -> list:
    return [c for c in contracts if c.get("mid") and c.get("iv")]


def _pick(contracts: list, key, cond=lambda c: True) -> Optional[dict]:
    pool = [c for c in contracts if cond(c)]
    return min(pool, key=key) if pool else None


def _by_delta(contracts: list, target: float, cond=lambda c: True) -> Optional[dict]:
    return _pick(contracts, lambda c: abs((c.get("delta") or 0) - target),
                 lambda c: c.get("delta") is not None and cond(c))


def _leg(contract: dict, qty: int) -> dict:
    return {"type": contract["type"], "qty": qty, "strike": contract["strike"], "price": contract["mid"],
            "iv": contract["iv"], "bid": contract.get("bid"), "ask": contract.get("ask")}


def stock_leg(S: float, qty: int = 1) -> dict:
    return {"type": "stock", "qty": qty, "strike": None, "price": S, "iv": None}


def build_preset(name: str, chain: dict) -> list:
    """Legs for a named strategy, with strikes chosen from the chain.

    Rules of thumb: "at the money" is the strike nearest the spot; sold
    options target delta 0.30 (0.20 for the condor's short strikes, 0.25 for
    the strangle); spreads and wings are about 5% / 2.5% of the spot wide.
    """
    S = chain["spot"]
    calls, puts = _quoted(chain["calls"]), _quoted(chain["puts"])
    if not calls or not puts:
        raise ValueError("no quoted options at this expiry")
    near = lambda c: abs(c["strike"] - S)  # noqa: E731
    atm_c, atm_p = _pick(calls, near), _pick(puts, near)
    legs: list = []
    if name == "long_call":
        legs = [_leg(atm_c, 1)]
    elif name == "long_put":
        legs = [_leg(atm_p, 1)]
    elif name == "covered_call":
        c = _by_delta(calls, 0.30, lambda c: c["strike"] > S)
        legs = [stock_leg(S), _leg(c, -1)] if c else []
    elif name == "cash_secured_put":
        p = _by_delta(puts, -0.30, lambda c: c["strike"] < S)
        legs = [_leg(p, -1)] if p else []
    elif name == "bull_call_spread":
        hi = _pick(calls, lambda c: abs(c["strike"] - S * 1.05), lambda c: c["strike"] > atm_c["strike"])
        legs = [_leg(atm_c, 1), _leg(hi, -1)] if hi else []
    elif name == "bear_put_spread":
        lo = _pick(puts, lambda c: abs(c["strike"] - S * 0.95), lambda c: c["strike"] < atm_p["strike"])
        legs = [_leg(atm_p, 1), _leg(lo, -1)] if lo else []
    elif name == "long_straddle":
        p = _pick(puts, lambda c: abs(c["strike"] - atm_c["strike"]))
        legs = [_leg(atm_c, 1), _leg(p, 1)]
    elif name == "long_strangle":
        c = _by_delta(calls, 0.25, lambda c: c["strike"] > S)
        p = _by_delta(puts, -0.25, lambda c: c["strike"] < S)
        legs = [_leg(c, 1), _leg(p, 1)] if c and p else []
    elif name == "iron_condor":
        w = S * 0.025
        sp = _by_delta(puts, -0.20, lambda c: c["strike"] < S)
        sc = _by_delta(calls, 0.20, lambda c: c["strike"] > S)
        lp = sp and _pick(puts, lambda c: abs(c["strike"] - (sp["strike"] - w)), lambda c: c["strike"] < sp["strike"])
        lc = sc and _pick(calls, lambda c: abs(c["strike"] - (sc["strike"] + w)), lambda c: c["strike"] > sc["strike"])
        legs = [_leg(lp, 1), _leg(sp, -1), _leg(sc, -1), _leg(lc, 1)] if lp and lc else []
    else:
        raise ValueError(f"unknown strategy {name}; choose one of {', '.join(PRESETS)}")
    if not legs:
        raise ValueError("this expiry has no strikes that fit that strategy")
    return legs


def compare_strategies(chain: dict, presets: Optional[list] = None, target: Optional[float] = None,
                       symbol: str = "the stock") -> list:
    """Every preset (or the ones named) on one chain, side by side.

    With a ``target`` price, each also gets its P/L if the stock is exactly
    there at expiry and that as a multiple of what it can lose, and the list
    is ranked: positions that make money at the target first, best reward for
    the risk at the target first, unlimited-loss positions last among equals.
    Presets that don't fit the chain are left out.
    """
    S, T, r, q, sigma = chain["spot"], chain["years"], chain["rate"], chain["dividend_yield"], chain["atm_iv"]
    names = [p for p in (presets or list(PRESETS)) if p in PRESETS]
    dist = market_cdf(chain)
    out = []
    for name in names:
        try:
            legs = build_preset(name, chain)
        except ValueError:
            continue
        res = analyze(legs, S, T, r, q, sigma=sigma, symbol=symbol, expiry=chain["expiry"], points=81, cdf=dist)
        row = {
            "preset": name, "name": PRESETS[name],
            "legs": [{"type": leg["type"], "qty": leg["qty"], "strike": leg["strike"]} for leg in legs],
            **{k: res[k] for k in ("net_debit", "max_profit", "max_loss", "unlimited_profit", "unlimited_loss",
                                   "breakevens", "profit_zones", "prob_profit", "return_on_risk", "scenarios")},
            "curve": {"prices": res["curves"]["prices"], "expiry": res["curves"]["expiry"]},
        }
        if target is not None and target > 0:
            pnl = position_pnl(legs, target)
            risk = None if res["unlimited_loss"] or not res["max_loss"] else -res["max_loss"]
            row["pnl_at_target"] = round(pnl, 2)
            row["reward_risk_at_target"] = round(pnl / risk, 3) if risk else None
        out.append(row)
    if target is not None and target > 0:
        def rank(row):
            rr = row["reward_risk_at_target"]
            return (row["pnl_at_target"] <= 0, row["unlimited_loss"], -(rr if rr is not None else -1e9),
                    -row["pnl_at_target"])
        out.sort(key=rank)
    return out


def legs_from_request(specs: list, chain: dict, max_legs: int = 6, entry: bool = False) -> list:
    """Price user-chosen legs [{type, qty, strike}] from the chain.

    With ``entry``, a leg's own ``price`` (what was paid or received when the
    position was opened) is kept instead of today's mid, so the analysis is of
    the position as held: break-evens, best and worst case and the chance of
    profit measured from the entry cost. IV still comes from today's chain.
    """
    if not isinstance(specs, list) or not specs:
        raise ValueError("legs must be a non-empty list")
    if len(specs) > max_legs:
        raise ValueError(f"at most {max_legs} legs")
    book = {("call", c["strike"]): c for c in chain["calls"]}
    book.update({("put", p["strike"]): p for p in chain["puts"]})
    legs = []
    for s in specs:
        kind = (s or {}).get("type")
        try:
            qty = int(s.get("qty"))
        except (TypeError, ValueError):
            raise ValueError("each leg needs an integer qty")
        if qty == 0 or abs(qty) > 100:
            raise ValueError("qty must be between -100 and 100, and not 0")
        if kind == "stock":
            legs.append(stock_leg(chain["spot"], qty))
            continue
        if kind not in ("call", "put"):
            raise ValueError("leg type must be call, put or stock")
        strike = _num(s.get("strike"))
        c = book.get((kind, strike))
        if c is None:
            raise ValueError(f"no {kind} at strike {strike} for {chain['expiry']}")
        if not c.get("mid") or not c.get("iv"):
            raise ValueError(f"the {strike:g} {kind} has no usable quote right now")
        leg = _leg(c, qty)
        if entry and _num((s or {}).get("price")) is not None:
            leg["price"] = _num(s["price"])
        legs.append(leg)
    return legs


def value_now(legs: list) -> float:
    """What the legs are worth at today's mids (the net debit to open them now)."""
    return round(sum(leg["qty"] * MULTIPLIER * leg["price"] for leg in legs), 2)


# ─────────────────────────────────────────────────────────────
# Scanner: cash-secured puts and covered calls across symbols
# ─────────────────────────────────────────────────────────────

SCAN_KINDS = ("cash_secured_put", "covered_call", "bull_put_spread", "bear_call_spread", "iron_condor")
# Defined-risk kinds are ranked by return on risk (premium / max loss); annualising
# that gives hundreds of percent. The others by annualised return on the capital.
DEFINED_RISK = ("bull_put_spread", "bear_call_spread", "iron_condor")


def scan_rank_key(kind: str):
    col = "return_pct" if kind in DEFINED_RISK else "annualized_pct"
    return lambda r: -r[col]


SPREAD_WIDTH = 0.025          # protective leg about 2.5% of the stock price beyond the short one


def pick_expiry(expiries: list, min_dte: int, max_dte: int, target: int = 30,
                today: Optional[_dt.date] = None) -> Optional[str]:
    """The expiry inside [min_dte, max_dte] closest to ``target`` days."""
    ok = [(abs(days_to_expiry(e, today) - target), e) for e in expiries
          if min_dte <= days_to_expiry(e, today) <= max_dte]
    return min(ok)[1] if ok else None


def is_monthly(expiry: str) -> bool:
    """A standard monthly expiry: the third Friday (or the Thursday before, when
    that Friday is a market holiday). Weeklies are every other expiry."""
    d = _dt.date.fromisoformat(expiry)
    return 15 <= d.day <= 21 and d.weekday() == 4 or 15 <= d.day <= 20 and d.weekday() == 3


def scan_expiry(expiries: list, min_dte: int, max_dte: int, target: int = 30,
                today: Optional[_dt.date] = None) -> Optional[str]:
    """The scanner's expiry: a monthly inside the window when there is one (that is
    where open interest and tight spreads are), else any expiry; closest to target."""
    monthly = [e for e in expiries if is_monthly(e)]
    return (pick_expiry(monthly, min_dte, max_dte, target, today)
            or pick_expiry(expiries, min_dte, max_dte, target, today))


def _short_pick(side: list, S: float, puts: bool, max_delta: float, min_oi: int, max_spread_pct: float):
    """The out-of-the-money short option with the most premium the filters allow."""
    pool = [c for c in _quoted(side)
            if c.get("delta") is not None and abs(c["delta"]) <= max_delta
            and c["open_interest"] >= min_oi
            and c["spread_pct"] is not None and c["spread_pct"] <= max_spread_pct
            and (c["strike"] < S if puts else c["strike"] > S)]
    return max(pool, key=lambda c: abs(c["delta"])) if pool else None


def _wing(side: list, short: dict, S: float, puts: bool):
    """The protective long option about SPREAD_WIDTH of the stock price further out."""
    want = short["strike"] - S * SPREAD_WIDTH if puts else short["strike"] + S * SPREAD_WIDTH
    return _pick(_quoted(side), lambda c: abs(c["strike"] - want),
                 lambda c: c["strike"] < short["strike"] if puts else c["strike"] > short["strike"])


def scan_candidate(kind: str, chain: dict, max_delta: float = 0.30, min_oi: int = 100,
                   max_spread_pct: float = 10.0) -> Optional[dict]:
    """The best trade of one kind in one chain that passes the filters, or None.

    The short option is the one whose |delta| is closest to ``max_delta``
    from below: the most premium the filters allow. Spreads and the condor
    add a protective option about 2.5% of the stock price further out, so
    their capital is the most they can lose, not the cash to secure them.
    """
    if kind not in SCAN_KINDS:
        raise ValueError(f"kind must be one of {SCAN_KINDS}")
    S, T, r, q = chain["spot"], chain["years"], chain["rate"], chain["dividend_yield"]
    pick = lambda puts: _short_pick(chain["puts"] if puts else chain["calls"], S, puts,  # noqa: E731
                                    max_delta, min_oi, max_spread_pct)
    shorts, legs = [], []
    if kind in ("cash_secured_put", "bull_put_spread", "iron_condor"):
        p = pick(True)
        if not p:
            return None
        shorts.append(p)
        legs.append(_leg(p, -1))
        if kind != "cash_secured_put":
            w = _wing(chain["puts"], p, S, True)
            if not w:
                return None
            legs.append(_leg(w, 1))
    if kind in ("covered_call", "bear_call_spread", "iron_condor"):
        c = pick(False)
        if not c:
            return None
        shorts.append(c)
        legs.append(_leg(c, -1))
        if kind == "covered_call":
            legs.insert(0, stock_leg(S))
        else:
            w = _wing(chain["calls"], c, S, False)
            if not w:
                return None
            legs.append(_leg(w, 1))
    # The chain's distribution, as the strategy builder uses, so both show the same chance of profit.
    res = analyze(legs, S, T, r, q, sigma=chain.get("atm_iv") or shorts[0]["iv"], points=3,
                  cdf=market_cdf(chain), ex_dividend=chain.get("ex_dividend"), expiry=chain["expiry"])
    premium = -res["net_debit"] if kind != "covered_call" else shorts[0]["mid"] * MULTIPLIER
    if premium <= 0:
        return None
    if kind == "cash_secured_put":
        capital = shorts[0]["strike"] * MULTIPLIER
    elif kind == "covered_call":
        capital = S * MULTIPLIER
    else:
        capital = -res["max_loss"]           # a spread's capital at risk is its worst case
    if capital <= 0:
        return None
    dte = max(chain.get("dte") or 1, 1)
    option_legs = [leg for leg in legs if leg["type"] != "stock"]
    return {
        "symbol": chain.get("symbol"),
        "kind": kind,
        "expiry": chain["expiry"],
        "dte": dte,
        "spot": S,
        "strike": shorts[0]["strike"],
        "strikes": " / ".join(f"{'+' if leg['qty'] > 0 else '-'}{leg['strike']:g}{leg['type'][0].upper()}"
                              for leg in sorted(option_legs, key=lambda x: x["strike"])),
        "legs": [{"type": leg["type"], "qty": leg["qty"], "strike": leg["strike"]} for leg in legs],
        "delta": shorts[0]["delta"],
        "iv": shorts[0]["iv"],
        "premium": round(premium, 2),
        "capital": round(capital, 2),
        "return_pct": round(premium / capital * 100.0, 2),
        "annualized_pct": round(premium / capital * 100.0 * 365.0 / dte, 1),
        "breakeven": res["breakevens"][0] if res["breakevens"] else None,
        "breakevens": res["breakevens"],
        "prob_profit": res["prob_profit"],
        "prob_model": res["prob_model"],
        "open_interest": min(x["open_interest"] for x in shorts),
        "spread_pct": max(x["spread_pct"] for x in shorts),
        "earnings_before_expiry": bool(chain.get("earnings_before_expiry")),
        "ex_dividend": (chain.get("ex_dividend") or {}).get("date") if chain.get("ex_dividend_before_expiry") else None,
        "assignment": ("likely" if any(a["level"] == "likely" for a in res["assignment"])
                       else "watch" if res["assignment"] else None),
    }
