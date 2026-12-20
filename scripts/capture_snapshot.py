"""Capture a real Tradeski data snapshot for the offline demo mode.

Talks to a locally-running Tradeski backend for market data, and to FRED's
public CSV endpoint for the macro strip (the backend route needs an API key
that is not configured locally, but the underlying series are public).

Writes frontend/demo-snapshot.js, and appends today's at-the-money implied
volatility for each ticker to frontend/data/iv_history.json (see record_iv).
"""
import csv
import datetime as dt
import io
import json
import os
import sys
import urllib.request

BACKEND = os.environ.get("TRADESKI_BACKEND", "http://127.0.0.1:8811")
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "frontend", "demo-snapshot.js")
IV_OUT = os.path.join(os.path.dirname(OUT), "data", "iv_history.json")
IV_TARGET_DTE = 30          # the expiry nearest a month out, like most IV indices
EOD_DIR = os.path.join(os.path.dirname(OUT), "data", "options")
# Every day's chains, kept: AlphaGlyph checks its model prices against them. Outside
# frontend/, so they are not deployed with the site.
ARCHIVE_DIR = os.path.join(os.path.dirname(os.path.dirname(OUT)), "data", "options-archive")

TICKER_SYMS = ["AAPL", "MSFT", "NVDA", "TSLA", "AMZN", "SOFI", "RDW", "GOOGL", "META", "SPY", "QQQ", "BTC-USD"]
# Coins have no listed options, so they skip the IV and option-chain captures.
OPTION_SYMS = [s for s in TICKER_SYMS if not s.endswith("-USD")]
TIMEFRAMES = ["1D", "5D", "1M", "3M", "6M", "1Y"]
DEFAULT_SYM = "AAPL"
# The ticker strip plus the scanner's default list.
EOD_SYMS = OPTION_SYMS + ["JPM"]

# The same series, labels and transformations as the backend's /macro route.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tracker.fred import _SERIES, _SERIES_UNITS, IMPACT, SOURCES  # noqa: E402

# (series_id, label, unit, description, fred transformation or None)
FRED_SERIES = [(sid, label, unit, desc, _SERIES_UNITS.get(sid))
               for sid, (label, unit, desc) in _SERIES.items()]

# Published daily or weekly, so an old date means FRED has been refusing this job.
FREQUENT_SERIES = ("DGS10", "T10Y2Y", "BAMLH0A0HYM2", "DCOILWTICO", "DHHNGSP", "GASREGW")
MACRO_MAX_DAYS = 14


def get(url, timeout=120):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return r.read()


def get_json(path, tries=6):
    """The backend rate-limits to 10/min, so back off and retry on 429."""
    import time
    for attempt in range(tries):
        try:
            raw = get(BACKEND + path)
            time.sleep(6.5)          # stay under the limiter for the next call
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt == tries - 1:
                raise
            time.sleep(20)
    raise RuntimeError("unreachable")


def fred_latest(series_id, transformation):
    """Last two valid observations from FRED's public CSV (no API key)."""
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=" + series_id
    if transformation:
        url += "&transformation=" + transformation
    text = get(url, timeout=60).decode("utf-8")
    rows = list(csv.reader(io.StringIO(text)))[1:]
    vals = []
    for row in rows:
        if len(row) < 2:
            continue
        date, v = row[0], row[-1].strip()
        if v in ("", "."):
            continue
        try:
            vals.append((date, float(v)))
        except ValueError:
            continue
    return vals[-2:]


def build_macro(previous=None):
    """The macro strip; a series FRED refuses keeps its entry from the `previous` strip."""
    out = {}
    for sid, label, unit, desc, tr in FRED_SERIES:
        try:
            obs = fred_latest(sid, tr)
        except Exception as e:  # noqa: BLE001
            print("  FRED %-13s FAILED %s" % (sid, e))
            obs = []
        if not obs and sid in (previous or {}):
            out[sid] = previous[sid]
            continue
        if not obs:
            out[sid] = {"label": label, "unit": unit, "description": desc,
                        "source": SOURCES.get(sid), "impact": IMPACT.get(sid),
                        "value": None, "prev_value": None, "date": None, "trend": "neutral"}
            continue
        date, val = obs[-1]
        prev = obs[-2][1] if len(obs) > 1 else None
        if prev is None:
            trend = "neutral"
        else:
            trend = "up" if val > prev else ("down" if val < prev else "neutral")
        out[sid] = {
            "label": label, "unit": unit, "description": desc,
            "source": SOURCES.get(sid), "impact": IMPACT.get(sid),
            "value": round(val, 3),
            "prev_value": round(prev, 3) if prev is not None else None,
            "date": date, "trend": trend,
        }
        print("  FRED %-13s %s (%s)" % (sid, out[sid]["value"], date))
    return out


def stale_macro(macro, today):
    """The daily and weekly series that are blank or over MACRO_MAX_DAYS old."""
    oldest = (today - dt.timedelta(days=MACRO_MAX_DAYS)).isoformat()
    return [sid for sid in FREQUENT_SERIES if (macro.get(sid, {}).get("date") or "") < oldest]


def nearest_expiry(expirations, target):
    """The expiry whose days-to-expiry is closest to ``target`` (None if there are none)."""
    return min(expirations, key=lambda e: abs(e["dte"] - target))["date"] if expirations else None


def merge_iv(history, day, readings):
    """Add one day's readings to the IV history (shared with capture_options)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from capture_options import merge_iv as merge
    return merge(history, day, readings)


def record_iv(endpoints, record=True):
    """Today's ATM implied vol at about 30 days, per ticker, into iv_history.json.

    Tradeski has no source for IV history, so it keeps its own: one reading a
    trading day from the day this started. The Options window shows where
    today's IV sits in that history once there are enough days to mean
    anything. Also stores the default symbol's chain in the snapshot, so the
    offline demo can show it.
    """
    print("options (ATM IV at ~%d days):" % IV_TARGET_DTE)
    readings = {}
    for s in OPTION_SYMS:
        try:
            exp = get_json("/options/expirations?symbol=%s" % s)
            expiry = nearest_expiry(exp.get("expirations") or [], IV_TARGET_DTE)
            if not expiry:
                print("  %-6s no listed options" % s)
                continue
            path = "/options/chain?symbol=%s&expiry=%s" % (s, expiry)
            chain = get_json(path)
            if s == DEFAULT_SYM and record:
                # The offline Options window opens on the backend's default expiry.
                # Not from zeroed quotes: main() keeps the previous snapshot's instead.
                endpoints["/options/expirations?symbol=%s" % s] = exp
                endpoints[path] = chain
                if exp.get("default") and exp["default"] != expiry:
                    key = "/options/chain?symbol=%s&expiry=%s" % (s, exp["default"])
                    endpoints[key] = get_json(key)
            if chain.get("atm_iv"):
                readings[s] = {"iv": chain["atm_iv"], "dte": chain["dte"]}
                print("  %-6s %s  IV %.1f%%" % (s, expiry, chain["atm_iv"] * 100))
        except Exception as e:  # noqa: BLE001
            print("  %-6s FAILED %s" % (s, e))
    if not readings or not record:
        return
    try:
        with io.open(IV_OUT, encoding="utf-8") as f:
            history = json.load(f)
    except (OSError, ValueError):
        history = {"note": "At-the-money implied volatility of the expiry nearest 30 days out, recorded by "
                           "scripts/capture_snapshot.py after each US close. Rows are [date, iv, days to expiry]."}
    # The close these quotes are from, not the date the run started: GitHub often
    # starts this job hours late, which used to stamp a close a day late. On a
    # holiday that close is the day before's, already recorded, so nothing is added.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from capture_options import session_day
    day = session_day(dt.datetime.now(dt.timezone.utc)).isoformat()
    # A rerun fills in symbols the first run missed; ones already recorded for
    # this close keep their row (on a holiday that is the day before's close).
    have = {s for s, rows in history.get("symbols", {}).items() if any(row[0] == day for row in rows)}
    readings = {s: r for s, r in readings.items() if s not in have}
    if not readings:
        print("IV for the %s close is already recorded" % day)
        return
    merge_iv(history, day, readings)
    os.makedirs(os.path.dirname(IV_OUT), exist_ok=True)
    with io.open(IV_OUT, "w", encoding="utf-8", newline="\n") as f:
        json.dump(history, f, separators=(",", ":"), sort_keys=True)
        f.write("\n")
    print("  wrote %s (%d symbols)" % (IV_OUT, len(readings)))


def previous_endpoints(prefix, path=OUT):
    """The endpoints starting with `prefix` in the snapshot already on disk, or {}."""
    try:
        with io.open(path, encoding="utf-8") as f:
            text = f.read()
        body = text[text.index("window.TRADESKI_SNAPSHOT = ") + len("window.TRADESKI_SNAPSHOT = "):].strip().rstrip(";")
        return {k: v for k, v in json.loads(body)["endpoints"].items() if k.startswith(prefix)}
    except (OSError, ValueError, KeyError):
        return {}


def capture_eod_chains():
    """Save each symbol's closing option chains (the nearest 10 expiries up to
    75 days out plus each week's last expiry up to 45 days out, strikes within
    30% of the spot) for the backend to fall back on: Yahoo serves option chains
    to this runner but refuses them to Render."""
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from tracker import options as opt
    from capture_options import capture_symbol   # the same capture the options-data job runs
    print("end-of-day option chains:")
    os.makedirs(EOD_DIR, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    saved = []
    for s in EOD_SYMS:
        out = capture_symbol(s, now)
        if not out:
            print("  %-6s FAILED (no chains; previous file kept)" % s)
            continue
        with io.open(os.path.join(EOD_DIR, s + ".json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(out, f, separators=(",", ":"), sort_keys=True)
            f.write("\n")
        saved.append(out)
        print("  %-6s %d expiries" % (s, len(out["chains"])))
    if saved:
        write_archive(opt.archive_day(saved, now))
    return len(saved)


def write_archive(day):
    """Write data/options-archive/<date>.json and add the date to index.json."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    with io.open(os.path.join(ARCHIVE_DIR, day["date"] + ".json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(day, f, separators=(",", ":"), sort_keys=True)
        f.write("\n")
    idx_path = os.path.join(ARCHIVE_DIR, "index.json")
    try:
        with io.open(idx_path, encoding="utf-8") as f:
            days = json.load(f).get("days", [])
    except (OSError, ValueError):
        days = []
    days = sorted(set(days) | {day["date"]})
    with io.open(idx_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump({"days": days}, f, indent=1)
        f.write("\n")
    print("  archived %s (%d symbols)" % (day["date"], len(day["symbols"])))


def main():
    endpoints = {}

    print("stats:")
    for s in TICKER_SYMS:
        try:
            endpoints["/stats?symbol=%s" % s] = get_json("/stats?symbol=%s" % s)
            print("  %-6s ok" % s)
        except Exception as e:  # noqa: BLE001
            print("  %-6s FAILED %s" % (s, e))

    print("price_history:")
    # every symbol at the default timeframe, plus every timeframe for the default symbol
    wanted = [(s, "1D") for s in TICKER_SYMS] + [(DEFAULT_SYM, tf) for tf in TIMEFRAMES if tf != "1D"]
    for sym, tf in wanted:
        key = "/price_history?symbol=%s&tf=%s" % (sym, tf)
        try:
            endpoints[key] = get_json(key)
            print("  %-6s %-3s ok" % (sym, tf))
        except Exception as e:  # noqa: BLE001
            print("  %-6s %-3s FAILED %s" % (sym, tf, e))

    print("screener:")
    for path in ("/screener",):
        try:
            endpoints[path] = get_json(path)
            print("  %s ok" % path)
        except Exception as e:  # noqa: BLE001
            print("  %s FAILED %s" % (path, e))

    # Chains first: none fresh means Yahoo served zeroed quotes (a run started
    # outside market hours), and IV read from those would poison the history.
    # GitHub sometimes starts this job hours late, inside the next session: live
    # quotes then are midday ones, and must not be saved as a close (2026-12-15).
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from capture_options import market_open
    if market_open(dt.datetime.now(dt.timezone.utc)):
        print("end-of-day option chains: skipped, the market is open")
        fresh = 0
    else:
        fresh = capture_eod_chains()
    record_iv(endpoints, record=bool(fresh))
    if not fresh:
        # The offline Options window keeps the last good chain rather than show
        # IV of 1-6% read from blank quotes (12-04 and 12-08, runs started overnight).
        kept = previous_endpoints("/options/")
        endpoints.update(kept)
        print("options: no fresh closing quotes, kept the previous snapshot's %d option endpoints" % len(kept))

    print("macro (FRED public CSV):")
    endpoints["/macro"] = build_macro(previous_endpoints("/macro").get("/macro"))

    # News needs a paid key and is not captured. The dashboard renders an empty
    # feed as "No news available", which is a clean state rather than an error.
    for s in TICKER_SYMS:
        endpoints["/news?symbol=%s" % s] = {"articles": [], "aggregate": {"label": "neutral", "score": 0}}

    # A wrong port or a dead backend fails every market call; writing then would
    # replace a good snapshot with one that only has the macro strip.
    missing = [s for s in TICKER_SYMS if "/stats?symbol=%s" % s not in endpoints]
    if missing:
        print("\nnot writing: no stats for %s (is the backend at %s?)" % (", ".join(missing), BACKEND))
        return 1

    payload = {
        "capturedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "defaultSymbol": DEFAULT_SYM,
        "note": "Captured from the Tradeski backend running locally against live market data. "
                "Macro series come from FRED's public CSV endpoint. News is not included.",
        "endpoints": endpoints,
    }

    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    js = (
        "/* Tradeski offline demo snapshot — generated, do not edit by hand.\n"
        "   Regenerate with scripts/capture_snapshot.py while the backend runs locally.\n"
        "   Captured: %s */\n"
        "window.TRADESKI_SNAPSHOT = %s;\n" % (payload["capturedAt"], body)
    )
    with io.open(OUT, "w", encoding="utf-8", newline="\n") as f:
        f.write(js)
    print("\nwrote %s  (%.1f KB, %d endpoints)" % (OUT, len(js) / 1024, len(endpoints)))


def check_macro():
    """Run after the commit, so old macro figures fail the job without losing the day's prices."""
    stale = stale_macro(previous_endpoints("/macro").get("/macro", {}), dt.date.today())
    if stale:
        print("macro figures over %d days old or blank: %s" % (MACRO_MAX_DAYS, ", ".join(stale)))
    return 1 if stale else 0


if __name__ == "__main__":
    if "--check-macro" in sys.argv:
        sys.exit(check_macro())
    sys.exit(main())
