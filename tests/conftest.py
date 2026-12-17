import secrets

import pytest

from partsbin import create_app
from partsbin.auth import store_password
from partsbin.db import get_db

PASSWORD = "correct horse battery"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("PARTSBIN_DB", str(tmp_path / "test.db"))
    app = create_app()
    app.config["TESTING"] = True
    return app


@pytest.fixture
def add_user(app):
    def add(username, role, password=PASSWORD):
        with app.app_context():
            cur = get_db().execute(
                "INSERT INTO user (username, role, stamp) VALUES (?, ?, ?)",
                (username, role, secrets.token_hex(16)),
            )
            store_password(cur.lastrowid, password)
            return cur.lastrowid
    return add


@pytest.fixture
def visit(app):
    """A browser that has opened the login page and sends its CSRF token."""
    def new():
        client = app.test_client()
        client.get("/login")
        use_csrf(client)
        return client
    return new


def use_csrf(client):
    client.get("/login", follow_redirects=True)
    with client.session_transaction() as s:
        client.environ_base["HTTP_X_CSRF_TOKEN"] = s.get("csrf", "")


def log_in(client, username, password=PASSWORD, **kwargs):
    response = client.post("/login", data={"username": username, "password": password}, **kwargs)
    if response.status_code == 302:
        use_csrf(client)
    return response


@pytest.fixture
def admin(visit, add_user):
    add_user("boss", "admin")
    client = visit()
    assert log_in(client, "boss").status_code == 302
    return client


@pytest.fixture
def viewer(visit, add_user):
    add_user("friend", "viewer")
    client = visit()
    assert log_in(client, "friend").status_code == 302
    return client
