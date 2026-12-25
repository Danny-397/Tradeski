"""Every request, /socket.io/ included, prints one line for Render's Logs tab."""

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "Plotly dashboard"), os.path.join(ROOT, "tests", "ski_eval")]

import run_eval  # noqa: E402


def test_requests_are_logged_including_socketio(monkeypatch, capsys):
    monkeypatch.setenv("FRED_API_KEY", "fixture")
    app = run_eval.install_fixtures(monkeypatch.setattr)
    client = app.app.test_client()
    capsys.readouterr()
    client.get("/health", headers={"CF-Connecting-IP": "198.51.100.7", "User-Agent": "UptimeBot/1.0"})
    client.get("/socket.io/?EIO=4&transport=polling", headers={"User-Agent": "probe"})
    lines = capsys.readouterr().out.splitlines()
    assert 'GET /health "UptimeBot/1.0"' in lines
    assert not any("198.51.100.7" in line for line in lines)  # visitors' IPs stay out of the logs
    assert any(line.startswith("GET /socket.io/ ") and line.endswith('"probe"') for line in lines)


def test_an_encoded_newline_cannot_forge_a_log_line(monkeypatch, capsys):
    monkeypatch.setenv("FRED_API_KEY", "fixture")
    app = run_eval.install_fixtures(monkeypatch.setattr)
    capsys.readouterr()
    app.app.test_client().get("/x%0AGET%20/forged", headers={"User-Agent": "probe"})
    lines = capsys.readouterr().out.splitlines()
    assert 'GET /x?GET /forged "probe"' in lines
