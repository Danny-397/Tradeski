"""The server keeps answering when the database is down, and prices come from memory."""

import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "Plotly dashboard"))

import app  # noqa: E402


def test_health_reports_a_database_outage(monkeypatch):
    monkeypatch.setattr(app, "_db_error", "Your account or project has exceeded the quota.")
    body = app.app.test_client().get("/health").get_json()
    assert body["status"] == "degraded"
    assert "quota" in body["db_error"]


def test_health_does_not_publish_the_database_address(monkeypatch):
    monkeypatch.setattr(app, "_db_error", 'connection to "db.internal", user "owner" failed')
    assert app.app.test_client().get("/health").get_json()["db_error"] == "database unavailable"


def test_health_ok_with_the_database(monkeypatch):
    monkeypatch.setattr(app, "_db_error", None)
    body = app.app.test_client().get("/health").get_json()
    assert body["status"] == "ok" and "db_error" not in body


def test_lost_database_is_a_clear_503(monkeypatch):
    psycopg2 = pytest.importorskip("psycopg2")

    def refuse(*_a, **_k):
        raise psycopg2.OperationalError("Your account or project has exceeded the quota.")
    monkeypatch.setattr(app.database, "get_user_by_email", refuse)
    res = app.app.test_client().post("/auth/login", json={"email": "a@b.co", "password": "longenough1"})
    assert res.status_code == 503
    assert res.get_json()["error"] == app.DB_DOWN_MSG


def test_latest_prices_keep_the_last_two_ticks(monkeypatch):
    monkeypatch.setattr(app, "_latest_prices", {})
    for p in (10.0, 11.0, 12.0):
        app._remember_price("AAPL", p)
    assert [t[1] for t in app._latest_prices["AAPL"]] == [11.0, 12.0]


def test_holding_uses_the_newest_price(monkeypatch):
    monkeypatch.setattr(app, "_latest_prices", {})
    app._remember_price("AAPL", 100.0)
    app._remember_price("AAPL", 110.0)
    monkeypatch.setattr(app, "get_stock_price", lambda s: (_ for _ in ()).throw(AssertionError("not needed")))
    h = app._enrich_holding({"symbol": "AAPL", "shares": 2, "avg_cost": 100.0})
    assert h["market_value"] == 220.0


def test_postgres_connect_cannot_hang(monkeypatch):
    # A database that never answers must fail like a refused one, or startup blocks forever.
    psycopg2 = pytest.importorskip("psycopg2")
    seen = {}
    monkeypatch.setattr(psycopg2, "connect", lambda *a, **k: seen.update(k))
    monkeypatch.setattr(app.database, "_USE_PG", True)
    app.database._connect()
    assert 0 < seen.get("connect_timeout", 0) <= 30
