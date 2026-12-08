import hashlib
import hmac
import ipaddress
import os
import secrets
import sqlite3
import threading
import unicodedata
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from zoneinfo import ZoneInfo

import geoip2.database
from dotenv import load_dotenv
from flask import Flask, abort, flash, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import psycopg
except ImportError:
    psycopg = None


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DB_PATH = Path(os.environ.get("VOTING_DB", BASE_DIR / "votes.sqlite3"))
GEOIP_PATH = Path(os.environ.get("GEOLITE2_PATH", BASE_DIR / "GeoLite2-Country.mmdb"))
DATABASE_URL = os.environ.get("DATABASE_URL", "")
USE_POSTGRES = bool(DATABASE_URL)
SECRET_KEY = os.environ.get("SECRET_KEY", "")
IP_HASH_SECRET = os.environ.get("IP_HASH_SECRET", "")
DIRECTOR_USERNAME = os.environ.get("DIRECTOR_USERNAME", "director")
DIRECTOR_PASSWORD = os.environ.get("DIRECTOR_PASSWORD", os.environ.get("ADMIN_PASSWORD", ""))
PSEUDO_USERNAME = os.environ.get("PSEUDO_ADMIN_USERNAME", "")
PSEUDO_PASSWORD = os.environ.get("PSEUDO_ADMIN_PASSWORD", "")
INITIAL_CANDIDATES = [name.strip() for name in os.environ.get("CANDIDATES", "Кандидат 1,Кандидат 2").split(",") if name.strip()]
LOCAL_TZ = ZoneInfo("Asia/Dushanbe")

if not SECRET_KEY or not IP_HASH_SECRET:
    raise RuntimeError("Set SECRET_KEY and IP_HASH_SECRET environment variables.")
if os.environ.get("VERCEL") == "1" and not DATABASE_URL:
    raise RuntimeError("Set DATABASE_URL to a persistent PostgreSQL database on Vercel.")
if USE_POSTGRES and psycopg is None:
    raise RuntimeError("Install psycopg[binary] to use DATABASE_URL.")
if not DIRECTOR_PASSWORD or not PSEUDO_USERNAME or not PSEUDO_PASSWORD:
    raise RuntimeError("Set DIRECTOR_PASSWORD and separate PSEUDO_ADMIN_USERNAME/PSEUDO_ADMIN_PASSWORD credentials.")
if DIRECTOR_USERNAME == PSEUDO_USERNAME:
    raise RuntimeError("Director and pseudo-admin usernames must be different.")
if len(INITIAL_CANDIDATES) < 2:
    raise RuntimeError("Set at least two initial candidates in CANDIDATES, separated by commas.")

app = Flask(__name__, static_folder=str(BASE_DIR / "public"), static_url_path="")
app.secret_key = SECRET_KEY
cookie_secure = os.environ.get("COOKIE_SECURE", "1") != "0"
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=cookie_secure)

# If hosted behind a reverse proxy, set TRUSTED_PROXY_COUNT to the exact number
# of trusted proxies. Leave unset for direct connections. Never trust arbitrary
# X-Forwarded-For headers from the public internet.
proxy_count = int(os.environ.get("TRUSTED_PROXY_COUNT", "0"))
if proxy_count:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_count, x_proto=proxy_count, x_host=0, x_port=0, x_prefix=0)


def connect_db():
    if USE_POSTGRES:
        raw = psycopg.connect(DATABASE_URL, prepare_threshold=None, sslmode="require")
        if not database_initialized:
            raw.execute("CREATE SCHEMA IF NOT EXISTS voting_private")
        return PostgresConnection(raw)
    raw = sqlite3.connect(DB_PATH, timeout=15)
    raw.row_factory = sqlite3.Row
    return SQLiteConnection(raw)


class HybridRow(dict):
    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class Result:
    def __init__(self, cursor, postgres=False):
        self.cursor = cursor
        self.postgres = postgres
        self.columns = [column.name for column in cursor.description] if postgres and cursor.description else []

    def _convert(self, row):
        if row is None or not self.postgres:
            return row
        return HybridRow(zip(self.columns, row))

    def fetchone(self):
        return self._convert(self.cursor.fetchone())

    def fetchall(self):
        return [self._convert(row) for row in self.cursor.fetchall()]


class SQLiteConnection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return self.raw.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type:
                self.raw.rollback()
            else:
                self.raw.commit()
        finally:
            self.raw.close()


class PostgresConnection:
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return Result(self.raw.execute(sql.replace("?", "%s"), params), postgres=True)

    def __enter__(self):
        self.raw.execute("SET search_path TO voting_private")
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type:
                self.raw.rollback()
            else:
                self.raw.commit()
        finally:
            self.raw.close()


def init_db():
    if not USE_POSTGRES:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        if USE_POSTGRES:
            db.execute("REVOKE ALL ON SCHEMA voting_private FROM PUBLIC, anon, authenticated")
        id_type = "BIGSERIAL PRIMARY KEY" if USE_POSTGRES else "INTEGER PRIMARY KEY AUTOINCREMENT"
        db.execute(f"""CREATE TABLE IF NOT EXISTS votes (
            id {id_type},
            full_name TEXT NOT NULL,
            voter_key TEXT NOT NULL UNIQUE,
            class_name TEXT NOT NULL,
            candidate TEXT NOT NULL,
            ip_hash TEXT NOT NULL UNIQUE,
            country_code TEXT NOT NULL,
            created_at TEXT NOT NULL,
            ip_address TEXT NOT NULL DEFAULT ''
        )""")
        if USE_POSTGRES:
            db.execute("ALTER TABLE votes ADD COLUMN IF NOT EXISTS ip_address TEXT NOT NULL DEFAULT ''")
        else:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(votes)")}
            if "ip_address" not in columns:
                # Existing votes cannot have their original raw IP recovered.
                db.execute("ALTER TABLE votes ADD COLUMN ip_address TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE TABLE IF NOT EXISTS candidates (name TEXT PRIMARY KEY, active INTEGER NOT NULL DEFAULT 1)")
        db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if USE_POSTGRES:
            for table in ("votes", "candidates", "settings"):
                db.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            db.execute("REVOKE ALL ON ALL TABLES IN SCHEMA voting_private FROM PUBLIC, anon, authenticated")
            db.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA voting_private FROM PUBLIC, anon, authenticated")
        candidate_count = db.execute("SELECT COUNT(*) FROM candidates WHERE active = 1").fetchone()[0]
        if not candidate_count:
            old_votes = [row[0] for row in db.execute("SELECT DISTINCT candidate FROM votes")]
            for name in dict.fromkeys(INITIAL_CANDIDATES + old_votes):
                db.execute("INSERT INTO candidates(name, active) VALUES (?, 1) ON CONFLICT(name) DO NOTHING", (name,))


database_initialized = False
database_init_lock = threading.Lock()


@app.before_request
def initialize_database_once():
    global database_initialized
    if database_initialized:
        return
    with database_init_lock:
        if not database_initialized:
            init_db()
            database_initialized = True


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


@app.before_request
def protect_post_requests():
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        expected = session.get("csrf", "")
        if not sent or not expected or not hmac.compare_digest(sent, expected):
            abort(400, "Форма устарела. Обновите страницу и попробуйте ещё раз.")


@app.context_processor
def inject_csrf():
    return {"csrf": csrf_token}


@app.after_request
def prevent_admin_page_caching(response):
    if request.path.startswith("/admin"):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    return response


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("admin_role") not in {"director", "pseudo"}:
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapped


def director_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("admin_role") != "director":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def current_candidates():
    with connect_db() as db:
        return [row[0] for row in db.execute("SELECT name FROM candidates WHERE active = 1 ORDER BY name COLLATE NOCASE")]


def get_deadline_utc():
    with connect_db() as db:
        row = db.execute("SELECT value FROM settings WHERE key = 'deadline_utc'").fetchone()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def deadline_local_value():
    deadline = get_deadline_utc()
    return deadline.astimezone(LOCAL_TZ).strftime("%Y-%m-%dT%H:%M") if deadline else ""


def voting_open():
    deadline = get_deadline_utc()
    return deadline is None or datetime.now(timezone.utc) < deadline


def request_ip():
    # Vercel overwrites X-Forwarded-For with the connecting public address.
    # On local deployments, use the direct peer address instead.
    raw = request.headers.get("x-forwarded-for", "").split(",")[-1].strip() if os.environ.get("VERCEL") == "1" else (request.remote_addr or "")
    try:
        parsed = ipaddress.ip_address(raw)
    except ValueError:
        abort(403, "Не удалось проверить IP-адрес.")
    if not parsed.is_global:
        abort(403, "Голосование доступно только с публичного IP-адреса Таджикистана.")
    return str(parsed)


def tajik_ip(ip):
    if os.environ.get("VERCEL") == "1":
        return request.headers.get("x-vercel-ip-country", "").upper() == "TJ"
    if not GEOIP_PATH.is_file():
        raise RuntimeError("Не настроена база GeoLite2-Country.")
    with geoip2.database.Reader(str(GEOIP_PATH)) as reader:
        try:
            return reader.country(ip).country.iso_code == "TJ"
        except geoip2.errors.AddressNotFoundError:
            return False


def voter_key(full_name, class_name):
    normalized = " ".join(unicodedata.normalize("NFKC", full_name).casefold().split())
    normalized_class = " ".join(unicodedata.normalize("NFKC", class_name).casefold().split())
    return hashlib.sha256(f"{normalized}\x00{normalized_class}".encode("utf-8")).hexdigest()


def ip_digest(ip):
    return hmac.new(IP_HASH_SECRET.encode("utf-8"), ip.encode("ascii"), hashlib.sha256).hexdigest()


@app.get("/")
def ballot():
    return render_template("ballot.html", candidates=current_candidates(), is_open=voting_open())


@app.post("/vote")
def cast_vote():
    if not voting_open():
        flash("Срок голосования завершён.", "error")
        return redirect(url_for("ballot"))
    full_name = " ".join(request.form.get("full_name", "").split())
    class_name = " ".join(request.form.get("class_name", "").split())
    candidate = request.form.get("candidate", "")
    if not (2 <= len(full_name) <= 120 and 1 <= len(class_name) <= 32 and candidate in current_candidates()):
        flash("Проверьте ФИО, класс и выбранного кандидата.", "error")
        return redirect(url_for("ballot"))

    try:
        ip = request_ip()
        if not tajik_ip(ip):
            flash("Голосование доступно только с IP, который GeoLite2 определяет как Таджикистан.", "error")
            return redirect(url_for("ballot"))
    except (RuntimeError, OSError):
        app.logger.exception("GeoIP lookup is unavailable")
        abort(503, "Проверка страны временно недоступна. Попробуйте позже.")

    try:
        with connect_db() as db:
            if not USE_POSTGRES:
                db.execute("BEGIN IMMEDIATE")
            # Store the raw IP for the director's detailed report. The pseudo-admin
            # only receives aggregate counts and has no route returning this field.
            db.execute(
                "INSERT INTO votes(full_name, voter_key, class_name, candidate, ip_hash, country_code, created_at, ip_address) VALUES (?, ?, ?, ?, ?, 'TJ', ?, ?)",
                (full_name, voter_key(full_name, class_name), class_name, candidate, ip_digest(ip), datetime.now(timezone.utc).isoformat(timespec="seconds"), ip),
            )
    except (sqlite3.IntegrityError, psycopg.IntegrityError if psycopg else sqlite3.IntegrityError):
        flash("С этого IP или с такими ФИО и классом голос уже принят.", "error")
        return redirect(url_for("ballot"))

    flash("Ваш голос принят.", "success")
    return redirect(url_for("ballot"))


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        username = request.form.get("username", "")
        supplied = request.form.get("password", "")
        role = None
        if hmac.compare_digest(username.encode(), DIRECTOR_USERNAME.encode()) and hmac.compare_digest(supplied.encode(), DIRECTOR_PASSWORD.encode()):
            role = "director"
        elif hmac.compare_digest(username.encode(), PSEUDO_USERNAME.encode()) and hmac.compare_digest(supplied.encode(), PSEUDO_PASSWORD.encode()):
            role = "pseudo"
        if role:
            session.clear()
            session["admin_role"] = role
            return redirect(url_for("admin_dashboard"))
        flash("Неверный логин или пароль.", "error")
    return render_template("login.html")


@app.post("/admin/logout")
@admin_required
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


@app.get("/admin")
@admin_required
def admin_dashboard():
    candidates = current_candidates()
    with connect_db() as db:
        totals = {row["candidate"]: row["count"] for row in db.execute("SELECT candidate, COUNT(*) AS count FROM votes GROUP BY candidate")}
        count = db.execute("SELECT COUNT(*) FROM votes").fetchone()[0]
    return render_template(
        "admin.html", totals=totals, count=count, candidates=candidates,
        role=session["admin_role"], deadline=deadline_local_value(), is_open=voting_open(),
    )


@app.post("/admin/candidates")
@admin_required
def add_candidate():
    name = " ".join(request.form.get("name", "").split())
    if not (2 <= len(name) <= 100):
        flash("Введите имя кандидата длиной от 2 до 100 символов.", "error")
        return redirect(url_for("admin_dashboard"))
    with connect_db() as db:
        try:
            db.execute("INSERT INTO candidates(name, active) VALUES (?, 1)", (name,))
        except sqlite3.IntegrityError:
            flash("Такой кандидат уже есть.", "error")
            return redirect(url_for("admin_dashboard"))
    flash("Кандидат добавлен.", "success")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/candidates/remove")
@admin_required
def remove_candidate():
    name = request.form.get("name", "")
    with connect_db() as db:
        active_count = db.execute("SELECT COUNT(*) FROM candidates WHERE active = 1").fetchone()[0]
        vote_count = db.execute("SELECT COUNT(*) FROM votes WHERE candidate = ?", (name,)).fetchone()[0]
        if active_count <= 2:
            flash("Нужно оставить не менее двух кандидатов.", "error")
        elif vote_count:
            flash("Нельзя убрать кандидата, за которого уже проголосовали.", "error")
        else:
            db.execute("UPDATE candidates SET active = 0 WHERE name = ?", (name,))
            flash("Кандидат убран из голосования.", "success")
    return redirect(url_for("admin_dashboard"))


@app.post("/admin/deadline")
@admin_required
def set_deadline():
    raw = request.form.get("deadline", "").strip()
    if raw:
        try:
            local_deadline = datetime.strptime(raw, "%Y-%m-%dT%H:%M").replace(tzinfo=LOCAL_TZ)
        except ValueError:
            flash("Укажите корректные дату и время.", "error")
            return redirect(url_for("admin_dashboard"))
        value = local_deadline.astimezone(timezone.utc).isoformat(timespec="seconds")
    else:
        value = ""
    with connect_db() as db:
        db.execute("INSERT INTO settings(key, value) VALUES ('deadline_utc', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))
    flash("Срок голосования обновлён." if value else "Срок убран; голосование открыто без дедлайна.", "success")
    return redirect(url_for("admin_dashboard"))


@app.get("/admin/details")
@admin_required
@director_required
def admin_details():
    with connect_db() as db:
        votes = db.execute("SELECT full_name, class_name, candidate, ip_address, country_code, created_at FROM votes ORDER BY id DESC").fetchall()
        count = db.execute("SELECT COUNT(*) FROM votes").fetchone()[0]
    return render_template("details.html", votes=votes, count=count)


if __name__ == "__main__":
    # Useful for local preview. Botkeep should start the production WSGI server
    # with: gunicorn app:app --bind 0.0.0.0:$SERVER_PORT
    port = int(os.environ.get("SERVER_PORT", os.environ.get("PORT", "8000")))
    app.run(host="0.0.0.0", port=port, debug=False)
