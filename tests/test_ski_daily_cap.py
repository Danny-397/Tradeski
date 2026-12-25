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


def test_briefings_share_a_daily_cap_that_free_replies_do_not_use_up(monkeypatch):
    monkeypatch.setenv("FRED_API_KEY", "fixture")
    app = run_eval.install_fixtures(monkeypatch.setattr)
    monkeypatch.setattr(app.limiter, "enabled", True)
    monkeypatch.setattr(app, "BRIEFING_DAILY_CAP", "2 per day")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    monkeypatch.setattr(app.anthropic, "Anthropic", lambda **kw: None)
    monkeypatch.setattr(app, "_run_ski", lambda *a, **k: {"reply": "All quiet.", "tool_outputs": []})
    monkeypatch.setattr(app.database, "get_credentials", lambda user_id: {"token_version": 0})
    holdings = []
    monkeypatch.setattr(app.database, "get_portfolio", lambda user_id: holdings)
    app.limiter.reset()
    client = app.app.test_client()

    def brief(user):
        return client.post("/briefing?refresh=1", headers={
            "Authorization": f"Bearer {app.auth.generate_token(user)}",
            "CF-Connecting-IP": f"203.0.113.{user}"}).status_code
    assert [brief(u) for u in range(1, 5)] == [200] * 4  # empty portfolios never call Claude
    holdings.append({"id": 1, "symbol": "AAPL", "shares": 1.0, "avg_cost": 1.0})
    codes = [brief(u) for u in range(1, 4)]
    app.limiter.reset()
    assert codes == [200, 200, 429]
