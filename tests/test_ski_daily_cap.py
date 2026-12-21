"""Ski's total daily cap is shared by every visitor, so rotating IPs can't
burn through the Anthropic credits the per-IP limits protect."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "Plotly dashboard"), os.path.join(ROOT, "tests", "ski_eval")]

import run_eval  # noqa: E402


def test_cap_counts_every_visitor_together(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "fixture")
    app = run_eval.install_fixtures(monkeypatch.setattr)
    monkeypatch.setattr(app.limiter, "enabled", True)
    monkeypatch.setattr(app, "SKI_DAILY_CAP", "2 per day")
    app.limiter.reset()
    client = app.app.test_client()
    # An empty message is answered with 400 before any API call, but still counts.
    codes = [client.post("/chat", json={}, headers={"CF-Connecting-IP": f"203.0.113.{i}"}).status_code
             for i in range(3)]
    app.limiter.reset()
    assert codes == [400, 400, 429]
