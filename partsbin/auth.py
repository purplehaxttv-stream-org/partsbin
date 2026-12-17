import hashlib
import re
import secrets
from hmac import compare_digest

import click
from flask import (
    Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session, url_for,
)
from flask.cli import with_appcontext
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

from .db import get_db

ROLES = ["viewer", "admin"]
MIN_PASSWORD = 12
MAX_PASSWORD = 200
USERNAME = re.compile(r"[A-Za-z0-9_.-]{2,32}")

LOCK_MINUTES = 15
MAX_FAILURES_PER_USER = 5
MAX_FAILURES_PER_IP = 20
SETUP_DAYS = 7

PUBLIC = {"static", "auth.login", "auth.setup"}
ANY_USER = {"auth.logout", "auth.account"}
# Viewers get only these, read-only. A route that is not listed here is admin-only.
VIEWER_PAGES = {"index", "locations", "projects", "project"}

DUMMY_HASH = generate_password_hash(secrets.token_hex(16))

bp = Blueprint("auth", __name__)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(32)
    return session["csrf"]


def csrf_field():
    return Markup('<input type="hidden" name="csrf_token" value="{}">').format(csrf_token())


def client_ip():
    # nginx overwrites X-Real-IP; X-Forwarded-For would be whatever the visitor sent.
    return request.headers.get("X-Real-IP") or request.remote_addr or ""


def wants_json():
    return request.is_json


def find_user(username):
    return get_db().execute("SELECT * FROM user WHERE username = ?", (username,)).fetchone()


def password_problem(password, confirm):
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    if len(password) > MAX_PASSWORD:
        return f"Use at most {MAX_PASSWORD} characters."
    if password != confirm:
        return "The two passwords do not match."
    return None


def store_password(user_id, password):
    stamp = secrets.token_hex(16)
    db = get_db()
    db.execute(
        "UPDATE user SET password_hash = ?, stamp = ?, setup_hash = '', setup_expires = NULL WHERE id = ?",
        (generate_password_hash(password), stamp, user_id),
    )
    db.commit()
    return stamp


def start_session(user_id, stamp):
    session.clear()
    session["uid"] = user_id
    session["stamp"] = stamp
    session.permanent = True


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def new_setup_link(user_id):
    token = secrets.token_urlsafe(32)
    db = get_db()
    db.execute(
        "UPDATE user SET password_hash = '', stamp = ?, setup_hash = ?, "
        "setup_expires = datetime('now', ?) WHERE id = ?",
        (secrets.token_hex(16), hash_token(token), f"+{SETUP_DAYS} days", user_id),
    )
    db.commit()
    return url_for("auth.setup", token=token, _external=True)


def locked_out(username, ip):
    db = get_db()
    db.execute("DELETE FROM login_failure WHERE at < datetime('now', ?)", (f"-{LOCK_MINUTES} minutes",))
    db.commit()
    by_user = db.execute(
        "SELECT COUNT(*) FROM login_failure WHERE username = ? AND ip = ?", (username, ip)
    ).fetchone()[0]
    by_ip = db.execute("SELECT COUNT(*) FROM login_failure WHERE ip = ?", (ip,)).fetchone()[0]
    return by_user >= MAX_FAILURES_PER_USER or by_ip >= MAX_FAILURES_PER_IP


def safe_next(target):
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("index")


@bp.before_app_request
def guard():
    g.user = None
    if request.endpoint == "static":
        return None

    if "uid" in session:
        row = get_db().execute("SELECT * FROM user WHERE id = ?", (session["uid"],)).fetchone()
        if row and compare_digest(row["stamp"], session.get("stamp", "")):
            g.user = row
        else:
            session.clear()

    if g.user is None and request.endpoint not in PUBLIC:
        if wants_json():
            return jsonify(error="login required"), 401
        target = request.full_path.rstrip("?") if request.method == "GET" else None
        return redirect(url_for("auth.login", next=target))

    if request.method not in ("GET", "HEAD", "OPTIONS"):
        sent = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not compare_digest(sent.encode(), session.get("csrf", "").encode()) or not sent:
            abort(400, "This page expired. Go back, reload it and try again.")

    if request.endpoint is None or request.endpoint in PUBLIC | ANY_USER or g.user["role"] == "admin":
        return None
    if request.endpoint in VIEWER_PAGES and request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    abort(403)


@bp.after_app_request
def security_headers(response):
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


@bp.app_context_processor
def template_helpers():
    user = g.get("user")
    return {
        "user": user,
        "is_admin": user is not None and user["role"] == "admin",
        "csrf_token": csrf_token,
        "csrf_field": csrf_field,
    }


@bp.route("/login", methods=["GET", "POST"])
def login():
    target = request.values.get("next", "")
    if g.user:
        return redirect(safe_next(target))
    error, status, username = None, 200, ""
    if request.method == "POST":
        username = request.form.get("username", "").strip()[:64]
        password = request.form.get("password", "")[:MAX_PASSWORD + 1]
        ip = client_ip()
        if locked_out(username, ip):
            error, status = f"Too many tries. Wait {LOCK_MINUTES} minutes and try again.", 429
        else:
            row = find_user(username)
            stored = row["password_hash"] if row and row["password_hash"] else DUMMY_HASH
            matches = check_password_hash(stored, password)
            db = get_db()
            if matches and stored != DUMMY_HASH:
                db.execute("DELETE FROM login_failure WHERE username = ? AND ip = ?", (username, ip))
                db.commit()
                start_session(row["id"], row["stamp"])
                return redirect(safe_next(target))
            db.execute("INSERT INTO login_failure (username, ip) VALUES (?, ?)", (username, ip))
            db.commit()
            error, status = "Wrong username or password.", 401
    no_users = get_db().execute("SELECT COUNT(*) FROM user").fetchone()[0] == 0
    return render_template(
        "login.html", error=error, next=target, username=username, no_users=no_users
    ), status


@bp.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("auth.login"))


@bp.route("/setup/<token>", methods=["GET", "POST"])
def setup(token):
    row = get_db().execute(
        "SELECT * FROM user WHERE setup_hash = ? AND setup_expires > datetime('now')", (hash_token(token),)
    ).fetchone()
    if row is None:
        return render_template("setup.html", person=None, error=None), 404
    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        error = password_problem(password, request.form.get("confirm", ""))
        if error is None:
            start_session(row["id"], store_password(row["id"], password))
            return redirect(url_for("index"))
    return render_template("setup.html", person=row, error=error, minimum=MIN_PASSWORD), 400 if error else 200


@bp.route("/account", methods=["GET", "POST"])
def account():
    error = None
    if request.method == "POST":
        ip = client_ip()
        if locked_out(g.user["username"], ip):
            error = f"Too many tries. Wait {LOCK_MINUTES} minutes and try again."
        elif not check_password_hash(g.user["password_hash"], request.form.get("current", "")[:MAX_PASSWORD + 1]):
            db = get_db()
            db.execute("INSERT INTO login_failure (username, ip) VALUES (?, ?)", (g.user["username"], ip))
            db.commit()
            error = "Your current password is wrong."
        else:
            password = request.form.get("password", "")
            error = password_problem(password, request.form.get("confirm", ""))
            if error is None:
                start_session(g.user["id"], store_password(g.user["id"], password))
                flash("Password changed. Your other devices have been logged out.")
                return redirect(url_for("auth.account"))
    return render_template("account.html", error=error, minimum=MIN_PASSWORD), 400 if error else 200


@bp.route("/people", methods=["GET", "POST"])
def people():
    db = get_db()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        role = request.form.get("role")
        if role not in ROLES:
            abort(400, "Unknown role.")
        if not USERNAME.fullmatch(username):
            flash("Usernames are 2 to 32 letters, numbers, dots, dashes or underscores.", "error")
        elif find_user(username):
            flash(f"{username} already exists.", "error")
        else:
            cur = db.execute(
                "INSERT INTO user (username, role, stamp) VALUES (?, ?, ?)",
                (username, role, secrets.token_hex(16)),
            )
            flash(f"Added {username} as {role}. Send them this link so they can choose a password:")
            flash(new_setup_link(cur.lastrowid), "link")
        return redirect(url_for("auth.people"))
    rows = db.execute(
        "SELECT *, setup_expires > datetime('now') AS setup_open FROM user ORDER BY role, username"
    ).fetchall()
    return render_template("people.html", people=rows, roles=ROLES, setup_days=SETUP_DAYS)


@bp.post("/people/<int:user_id>")
def person(user_id):
    db = get_db()
    row = db.execute("SELECT * FROM user WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        abort(404)
    if row["id"] == g.user["id"]:
        abort(400, "You cannot change your own role, reset or remove yourself. Ask another admin.")
    action = request.form.get("action")
    if action == "role":
        role = request.form.get("role")
        if role not in ROLES:
            abort(400, "Unknown role.")
        db.execute("UPDATE user SET role = ? WHERE id = ?", (role, user_id))
        db.commit()
        flash(f"{row['username']} is now {role}.")
    elif action == "reset":
        flash(f"{row['username']} is logged out. Send them this link so they can choose a new password:")
        flash(new_setup_link(user_id), "link")
    elif action == "remove":
        db.execute("DELETE FROM user WHERE id = ?", (user_id,))
        db.commit()
        flash(f"Removed {row['username']}.")
    else:
        abort(400, "Unknown action.")
    return redirect(url_for("auth.people"))


def prompt_password():
    while True:
        password = click.prompt("Password", hide_input=True)
        problem = password_problem(password, click.prompt("Again", hide_input=True))
        if problem is None:
            return password
        click.echo(problem)


@click.command("add-user")
@click.argument("username")
@click.option("--role", type=click.Choice(ROLES), default="viewer", show_default=True)
@with_appcontext
def add_user_command(username, role):
    if not USERNAME.fullmatch(username):
        raise click.ClickException("Usernames are 2 to 32 letters, numbers, dots, dashes or underscores.")
    if find_user(username):
        raise click.ClickException(f"{username} already exists. Use set-password to change their password.")
    password = prompt_password()
    db = get_db()
    cur = db.execute(
        "INSERT INTO user (username, role, stamp) VALUES (?, ?, ?)", (username, role, secrets.token_hex(16))
    )
    store_password(cur.lastrowid, password)
    click.echo(f"Added {username} as {role}.")


@click.command("set-password")
@click.argument("username")
@with_appcontext
def set_password_command(username):
    row = find_user(username)
    if row is None:
        raise click.ClickException(f"No user called {username}.")
    store_password(row["id"], prompt_password())
    click.echo(f"Password changed for {row['username']}.")


def init_app(app):
    app.register_blueprint(bp)
    app.cli.add_command(add_user_command)
    app.cli.add_command(set_password_command)
