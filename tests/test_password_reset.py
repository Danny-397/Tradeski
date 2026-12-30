"""Password reset by emailed link, and cancelling sign-ins."""

import contextlib
import os
import re
import sqlite3
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "Plotly dashboard")]

import app  # noqa: E402
import tracker.database as db  # noqa: E402
from tracker import auth, mailer  # noqa: E402

EMAIL, OLD, NEW = "person@example.com", "old password", "new password"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(app, "_db_error", None)
    db.init_db()
    monkeypatch.setattr(app.limiter, "enabled", False)
    monkeypatch.setenv("MAIL_SERVER", "smtp.example.com")
    monkeypatch.setenv("MAIL_DEFAULT_SENDER", "no-reply@example.com")
    return app.app.test_client()


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(mailer, "send", lambda subject, to, body: sent.append((subject, to, body)))
    return sent


def register(client, email=EMAIL):
    return client.post("/auth/register", json={"email": email, "password": OLD}).get_json()["token"]


def login(client, password):
    return client.post("/auth/login", json={"email": EMAIL, "password": password})


def me(client, token):
    return client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code


def link_token(outbox):
    return re.search(r"/app#reset=([\w.-]+)\n", outbox[-1][2]).group(1)


def reset(client, token, password=NEW):
    return client.post("/auth/reset", json={"token": token, "password": password})


def test_a_reset_changes_the_password_and_signs_out_every_device(client, outbox):
    stolen = register(client)
    other = register(client, "other@example.com")
    assert client.post("/auth/forgot", json={"email": " Person@Example.com "}).status_code == 200
    assert outbox[0][1] == EMAIL
    r = reset(client, link_token(outbox))
    assert r.status_code == 200 and me(client, r.get_json()["token"]) == 200
    assert me(client, stolen) == 401
    assert me(client, other) == 200                      # nobody else is affected
    assert login(client, OLD).status_code == 401
    assert login(client, NEW).status_code == 200
    assert outbox[-1][0] == "Your Tradeski password was changed" and outbox[-1][1] == EMAIL


def test_a_link_works_once(client, outbox):
    register(client)
    client.post("/auth/forgot", json={"email": EMAIL})
    token = link_token(outbox)
    assert reset(client, token).status_code == 200
    assert reset(client, token, "third password").status_code == 400
    assert login(client, NEW).status_code == 200


def test_two_uses_at_the_same_moment_cannot_both_win(client):
    register(client)
    user = db.get_user_by_email(EMAIL)
    assert db.replace_password(user["id"], user["password_hash"], "first")
    assert not db.replace_password(user["id"], user["password_hash"], "second")


def test_expired_forged_and_wrong_kind_of_tokens_are_refused(client, monkeypatch):
    session = register(client)
    user = db.get_user_by_email(EMAIL)
    good = auth.generate_reset_token(user["id"], user["password_hash"])
    assert auth.read_reset_token(good) and auth.read_reset_token(good, max_age=-1) is None
    assert auth.verify_token(good) is None               # a reset link is not a sign-in
    for bad in (session, good + "x", "", None, 5, ["a"]):
        assert reset(client, bad).status_code == 400, bad
    assert reset(client, good, "short").status_code == 400
    assert reset(client, good, None).status_code == 400
    assert login(client, OLD).status_code == 200


def test_the_answer_does_not_say_whether_an_account_exists(client, outbox):
    register(client)
    known = client.post("/auth/forgot", json={"email": EMAIL})
    unknown = client.post("/auth/forgot", json={"email": "nobody@example.com"})
    assert (known.status_code, known.data) == (unknown.status_code, unknown.data)
    assert len(outbox) == 1


def test_the_link_ignores_the_host_header(client, outbox):
    register(client)
    client.post("/auth/forgot", json={"email": EMAIL}, headers={"Host": "evil.example"})
    assert app.FRONTEND_URL + "/app#reset=" in outbox[0][2] and "evil" not in outbox[0][2]


def test_without_a_mail_server_it_says_so(client, monkeypatch):
    monkeypatch.delenv("MAIL_SERVER")
    assert client.post("/auth/forgot", json={"email": EMAIL}).status_code == 503


@pytest.mark.parametrize("body", [[], "x", {"email": 5}, {"email": ["a"]}, {}])
def test_malformed_requests_are_refused(client, body):
    assert client.post("/auth/forgot", json=body).status_code == 400


def test_one_inbox_cannot_be_flooded_from_many_addresses(client, outbox, monkeypatch):
    register(client)
    monkeypatch.setattr(app.limiter, "enabled", True)
    app.limiter.reset()
    codes = [client.post("/auth/forgot", json={"email": EMAIL},
                         headers={"CF-Connecting-IP": f"203.0.113.{i}"}).status_code for i in range(5)]
    app.limiter.reset()
    assert codes == [200, 200, 200, 429, 429] and len(outbox) == 3


def test_sign_out_everywhere_cancels_all_sign_ins(client):
    first = register(client)
    second = login(client, OLD).get_json()["token"]
    assert client.post("/auth/logout-all").status_code == 401
    assert client.post("/auth/logout-all", headers={"Authorization": f"Bearer {first}"}).status_code == 200
    assert me(client, first) == me(client, second) == 401
    assert me(client, login(client, OLD).get_json()["token"]) == 200


def test_existing_accounts_and_sign_ins_survive_the_upgrade(tmp_path, monkeypatch, client):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE COLLATE NOCASE, "
                 "password_hash TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')))")
    conn.execute("INSERT INTO users (email, password_hash) VALUES (?, ?)", (EMAIL, auth.hash_password(OLD)))
    conn.commit()
    conn.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    db.init_db()                                         # runs on every start
    before_versions = auth._serializer().dumps({"uid": 1})
    assert me(client, before_versions) == 200
    db.cancel_tokens(1)
    assert me(client, before_versions) == 401


def test_the_tables_are_brought_up_to_date_once_an_outage_ends(client, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "after-outage.db"))
    monkeypatch.setattr(app, "_db_error", "the database was down at startup")
    assert me(client, register(client)) == 200
    assert app._db_error is None


def test_a_mail_failure_does_not_log_the_link(monkeypatch, caplog):
    monkeypatch.setenv("MAIL_SERVER", "smtp.example.com")

    def refuse(host, port):
        raise OSError("refused")
    monkeypatch.setattr(mailer, "_connect", refuse)
    mailer._deliver("Reset", EMAIL, "https://x/app#reset=SECRET")
    assert "OSError" in caplog.text and "SECRET" not in caplog.text and EMAIL not in caplog.text


def test_an_email_is_dated_and_identified_by_the_sender_domain(monkeypatch):
    sent = []

    class Smtp(contextlib.nullcontext):
        def __enter__(self):
            return self

        def send_message(self, msg, to_addrs):
            sent.append(msg)

    monkeypatch.setenv("MAIL_SERVER", "smtp.example.com")
    monkeypatch.delenv("MAIL_USERNAME", raising=False)
    monkeypatch.setenv("MAIL_DEFAULT_SENDER", "Tradeski <no-reply@example.com>")
    monkeypatch.setattr(mailer, "_connect", lambda host, port: Smtp())
    mailer._deliver("Reset", EMAIL, "body")
    assert sent[0]["Date"] and sent[0]["Message-ID"].endswith("@example.com>")
