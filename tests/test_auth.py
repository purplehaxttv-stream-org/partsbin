import html
import re

import pytest
from conftest import PASSWORD, log_in

from partsbin.auth import ANY_USER, PUBLIC, VIEWER_PAGES
from partsbin.db import get_db


def query(app, sql, *args):
    with app.app_context():
        return [tuple(r) for r in get_db().execute(sql, args).fetchall()]


def setup_link(page):
    return html.unescape(re.search(r'value="(https?://[^"]+/setup/[^"]+)"', page).group(1))


def urls(app):
    for rule in app.url_map.iter_rules():
        path = re.sub(r"<[^>]+>", "1", rule.rule)
        for method in rule.methods - {"HEAD", "OPTIONS"}:
            yield rule.endpoint, method, path


def test_every_page_needs_a_login(app, visit):
    for endpoint, method, path in urls(app):
        if endpoint in PUBLIC:
            continue
        response = visit().open(path, method=method)
        assert response.status_code == 302, (method, path)
        assert "/login" in response.headers["Location"], (method, path)


def test_json_request_without_login_gets_401(visit):
    assert visit().post("/part/1/adjust", json={"delta": 1}).status_code == 401


def test_viewer_is_refused_everything_not_listed(app, admin, viewer):
    admin.post("/part/new", data={"name": "Servo", "qty": 3})
    admin.post("/projects", data={"name": "Flag"})
    admin.post("/locations", data={"name": "Drawer"})
    for endpoint, method, path in urls(app):
        if endpoint in PUBLIC | ANY_USER:
            continue
        expected = 200 if endpoint in VIEWER_PAGES and method == "GET" else 403
        assert viewer.open(path, method=method).status_code == expected, (method, path)
    assert viewer.post("/part/1/adjust", json={"delta": -1}).status_code == 403
    assert query(app, "SELECT qty FROM part") == [(3,)]
    assert query(app, "SELECT COUNT(*) FROM project") == [(1,)]


def test_viewer_sees_no_editing_controls(admin, viewer):
    admin.post("/part/new", data={"name": "Servo", "qty": 3})
    admin.post("/projects", data={"name": "Flag"})
    admin.post("/project/1", data={"action": "add", "part_name": "Servo", "qty": 1})
    for path in ("/", "/locations", "/projects", "/project/1"):
        page = viewer.get(path).get_data(as_text=True)
        forms = re.findall(r'<form method="post"[^>]*>', page)
        assert len(forms) == 1 and "/logout" in forms[0], path
        assert "data-delta" not in page and "+ Add part" not in page and "/people" not in page


@pytest.mark.parametrize("token", [None, "", "wrong"])
def test_changes_need_the_csrf_token(app, admin, token):
    if token is None:
        del admin.environ_base["HTTP_X_CSRF_TOKEN"]
    else:
        admin.environ_base["HTTP_X_CSRF_TOKEN"] = token
    assert admin.post("/part/new", data={"name": "Servo", "qty": 1}).status_code == 400
    assert query(app, "SELECT COUNT(*) FROM part") == [(0,)]


def test_every_post_form_carries_the_token(admin):
    admin.post("/part/new", data={"name": "Servo", "qty": 1})
    admin.post("/projects", data={"name": "Flag"})
    admin.post("/project/1", data={"action": "add", "part_name": "Servo", "qty": 1})
    admin.post("/locations", data={"name": "Drawer"})
    admin.post("/people", data={"username": "friend", "role": "viewer"})
    for path in ("/", "/part/new", "/part/1/edit", "/locations", "/projects", "/project/1", "/people", "/account"):
        page = admin.get(path).get_data(as_text=True)
        for form in re.findall(r'<form method="post".*?</form>', page, re.S):
            assert 'name="csrf_token"' in form, (path, form[:120])


def test_wrong_password_and_unknown_user_look_the_same(visit, add_user):
    add_user("boss", "admin")
    client = visit()
    wrong = log_in(client, "boss", "nope")
    unknown = log_in(client, "nobody", "nope")
    assert wrong.status_code == unknown.status_code == 401
    assert b"Wrong username or password." in wrong.data and b"Wrong username or password." in unknown.data


def test_lockout_blocks_even_the_right_password(app, visit, add_user):
    add_user("boss", "admin")
    client = visit()
    for _ in range(5):
        assert log_in(client, "BOSS", "nope").status_code == 401
    assert log_in(client, "boss").status_code == 429
    elsewhere = visit()
    assert log_in(elsewhere, "boss", headers={"X-Real-IP": "192.168.1.50"}).status_code == 302
    with app.app_context():
        get_db().execute("UPDATE login_failure SET at = datetime('now', '-16 minutes')")
        get_db().commit()
    assert log_in(client, "boss").status_code == 302


def test_forwarded_for_header_cannot_dodge_the_lockout(visit, add_user):
    add_user("boss", "admin")
    client = visit()
    for n in range(5):
        log_in(client, "boss", "nope", headers={"X-Forwarded-For": f"10.0.0.{n}"})
    assert log_in(client, "boss", headers={"X-Forwarded-For": "10.0.0.99"}).status_code == 429


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)"])
def test_login_never_redirects_off_site(visit, add_user, target):
    add_user("boss", "admin")
    client = visit()
    response = client.post("/login", data={"username": "boss", "password": PASSWORD, "next": target})
    assert response.headers["Location"] == "/"


def test_login_returns_to_the_page_you_wanted(visit, add_user):
    add_user("boss", "admin")
    client = visit()
    assert client.get("/?q=servo").headers["Location"] == "/login?next=/?q%3Dservo"
    response = client.post("/login", data={"username": "boss", "password": PASSWORD, "next": "/?q=servo"})
    assert response.headers["Location"] == "/?q=servo"


def test_session_cookie_flags(visit, add_user):
    add_user("boss", "admin")
    cookie = log_in(visit(), "boss").headers["Set-Cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie


def test_add_person_and_choose_password_once(app, admin, visit):
    page = admin.post("/people", data={"username": "friend", "role": "viewer"}, follow_redirects=True)
    link = setup_link(page.get_data(as_text=True))
    assert log_in(visit(), "friend", "").status_code == 401
    assert query(app, "SELECT COUNT(*) FROM user WHERE setup_hash = ?", link.rsplit("/", 1)[1]) == [(0,)]

    friend = visit()
    assert friend.post(link, data={"password": "short", "confirm": "short"}).status_code == 400
    assert friend.post(link, data={"password": PASSWORD, "confirm": "different one"}).status_code == 400
    assert friend.post(link, data={"password": PASSWORD, "confirm": PASSWORD}).status_code == 302
    assert friend.get("/").status_code == 200
    assert friend.get("/part/new").status_code == 403
    assert visit().get(link).status_code == 404
    assert log_in(visit(), "friend").status_code == 302


def test_expired_setup_link(app, admin, visit):
    page = admin.post("/people", data={"username": "friend", "role": "viewer"}, follow_redirects=True)
    link = setup_link(page.get_data(as_text=True))
    with app.app_context():
        get_db().execute("UPDATE user SET setup_expires = datetime('now', '-1 minute') WHERE username = 'friend'")
        get_db().commit()
    assert visit().get(link).status_code == 404


def test_setup_link_uses_https_behind_nginx(app, add_user):
    add_user("boss", "admin")
    client = app.test_client()
    behind_nginx = {"base_url": "http://partsbin.purplehax.com", "headers": {"X-Forwarded-Proto": "https"}}

    def token():
        return re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login", follow_redirects=True, **behind_nginx).text).group(1)

    client.post("/login", data={"username": "boss", "password": PASSWORD, "csrf_token": token()}, **behind_nginx)
    client.post("/people", data={"username": "friend", "role": "viewer", "csrf_token": token()}, **behind_nginx)
    page = client.get("/people", **behind_nginx).text
    assert setup_link(page).startswith("https://partsbin.purplehax.com/setup/")


def test_bad_usernames_roles_and_duplicates(app, admin):
    admin.post("/people", data={"username": "<script>", "role": "viewer"})
    admin.post("/people", data={"username": "BOSS", "role": "viewer"})
    assert admin.post("/people", data={"username": "friend", "role": "owner"}).status_code == 400
    assert query(app, "SELECT username FROM user") == [("boss",)]


def test_role_change_applies_to_an_open_session(app, admin, viewer):
    friend_id = query(app, "SELECT id FROM user WHERE username = 'friend'")[0][0]
    assert viewer.get("/part/new").status_code == 403
    admin.post(f"/people/{friend_id}", data={"action": "role", "role": "admin"})
    assert viewer.get("/part/new").status_code == 200
    admin.post(f"/people/{friend_id}", data={"action": "role", "role": "viewer"})
    assert viewer.get("/part/new").status_code == 403


@pytest.mark.parametrize("action", ["reset", "remove"])
def test_reset_and_remove_end_open_sessions(app, admin, viewer, visit, action):
    friend_id = query(app, "SELECT id FROM user WHERE username = 'friend'")[0][0]
    admin.post(f"/people/{friend_id}", data={"action": action})
    assert viewer.get("/").status_code == 302
    assert log_in(visit(), "friend").status_code == 401


def test_admin_cannot_lock_themselves_out(app, admin):
    for data in ({"action": "role", "role": "viewer"}, {"action": "remove"}, {"action": "reset"}):
        assert admin.post("/people/1", data=data).status_code == 400
    assert query(app, "SELECT role FROM user") == [("admin",)]


def test_password_change_logs_out_other_devices(admin, visit):
    other = visit()
    log_in(other, "boss")
    new = "a different long password"
    assert admin.post("/account", data={"current": "nope", "password": new, "confirm": new}).status_code == 400
    assert admin.post("/account", data={"current": PASSWORD, "password": new, "confirm": new}).status_code == 302
    assert admin.get("/").status_code == 200
    assert other.get("/").status_code == 302
    assert log_in(visit(), "boss").status_code == 401
    assert log_in(visit(), "boss", new).status_code == 302


def test_logout(admin):
    assert admin.post("/logout").status_code == 302
    assert admin.get("/").status_code == 302


def test_command_line_creates_the_first_admin(app, visit):
    assert b"No accounts yet" in visit().get("/login").data
    runner = app.test_cli_runner()
    result = runner.invoke(args=["add-user", "boss", "--role", "admin"], input=f"short\nshort\n{PASSWORD}\n{PASSWORD}\n")
    assert result.exit_code == 0 and "Added boss as admin." in result.output
    assert PASSWORD not in result.output
    client = visit()
    assert log_in(client, "boss").status_code == 302
    assert client.get("/people").status_code == 200
    assert runner.invoke(args=["add-user", "boss"]).exit_code != 0
    new = "a different long password"
    assert runner.invoke(args=["set-password", "boss"], input=f"{new}\n{new}\n").exit_code == 0
    assert client.get("/").status_code == 302
    assert log_in(visit(), "boss", new).status_code == 302


def test_workers_share_one_secret_key(app):
    from partsbin import create_app
    assert create_app().secret_key == app.secret_key and len(app.secret_key) == 64
