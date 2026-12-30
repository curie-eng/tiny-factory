"""HTTP boundary for the factory. All nodes use the same PostgreSQL database."""
import base64
import hashlib
import json
import re
import secrets
import sys
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode

import httpx
import mistune
import nh3
from cryptography.fernet import Fernet
from flask import Flask, Response, abort, g, jsonify, redirect, request, send_from_directory
from werkzeug.exceptions import HTTPException

from .domain import missing_setup, parse_pos_int as number, scrub_secrets, validate_settings

STATIC = Path(__file__).resolve().parents[1] / "web/static"
COOKIE = "tf_session"
OAUTH = "tf_github_state"
FLAGS = dict(secure=True, httponly=True, samesite="Lax")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
       "img-src 'self' data: https://avatars.githubusercontent.com/u/; connect-src 'self'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'")
SCHEMA = """
CREATE TABLE IF NOT EXISTS web_sessions (
    sid text PRIMARY KEY, login text NOT NULL, csrf text NOT NULL, github bytea,
    github_id bigint, expires timestamptz NOT NULL, last_seen timestamptz);
CREATE TABLE IF NOT EXISTS web_attempts (
    bucket text PRIMARY KEY, attempts int, expires timestamptz, locked timestamptz);
CREATE TABLE IF NOT EXISTS web_oauth (
    state text PRIMARY KEY, browser text, verifier text, signin_version bigint NOT NULL DEFAULT 0,
    expires timestamptz);
CREATE TABLE IF NOT EXISTS web_audit (
    at timestamptz DEFAULT now(), actor text, github boolean, action text, tickets bigint[], outcome text);
CREATE TABLE IF NOT EXISTS web_tokens (
    token_hash text PRIMARY KEY, name text NOT NULL, role text NOT NULL, created timestamptz DEFAULT now());
"""

@dataclass(frozen=True)
class Snapshot:
    revision: tuple
    shared: dict
    tickets: str
    checksum: str

MD_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "ul", "ol", "li", "a", "code", "pre", "em", "strong", "blockquote", "hr", "br"}
STALE_CONFLICT = re.compile(r"The conflict merge state is no longer available\.?", re.I)
markdown = mistune.create_markdown(escape=False)

def render_md(text):
    return nh3.clean(markdown(text or ""), tags=MD_TAGS, attributes={"a": {"href"}}, url_schemes={"http", "https"},
                     clean_content_tags={"script", "style"}, link_rel="noopener noreferrer",
                     set_tag_attribute_values={"a": {"target": "_blank"}})

def clean_text(value):
    out = re.sub(r"[^\S\n]+", " ", STALE_CONFLICT.sub("", value if isinstance(value, str) else "")).strip()
    return "" if re.fullmatch(r"(Update failed|Conflict fix failed|Conflict failed):?", out, re.I) else out

def render_inline(text):
    html = render_md(text).strip()
    return html[3:-4] if html.startswith("<p>") and html.endswith("</p>") and "<p>" not in html[3:-4] else html

def render_ticket(ticket):
    t = dict(ticket)
    t["summary_html"] = render_md(clean_text(t.get("summary")))
    t["question_html"] = render_md(t.get("question") or "")
    t["failure_html"] = render_md(clean_text(t.get("failure")))
    t["messages"] = [dict(m, text_html=render_md(clean_text(m.get("text")) if m.get("who") == "agent" else (m.get("text") or ""))) for m in t.get("messages") or []]
    t["tested_html"] = [render_inline(str(item)) for item in (t.get("tested") if isinstance(t.get("tested"), list) else [])]
    return t

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()

def _parse_role_lines(path, label, seen, on_item, allowed=("admin", "member", "viewer")):
    for line in path.read_text().splitlines() if path.exists() else ():
        if not line.strip(): continue
        name, _, rest = line.partition(":")
        role, _, value = rest.partition(":")
        name, value = name.strip(), value.strip()
        if role not in allowed or not name or not value or on_item(name, role, value, seen):
            raise ValueError(f"Invalid or duplicate {label}.")

def accounts(config, directory):
    users = {}
    admin, password = config.get("TF_ADMIN_USER"), config.get("TF_ADMIN_PASSWORD")
    if not (admin and password) and (directory / "admin-login").exists():
        admin, _, password = (directory / "admin-login").read_text().partition("\n")[0].partition(":")
    if admin and password and admin.strip() and password.strip():
        users[admin.strip()] = ("admin", password.strip())
    def add_user(name, role, pw, seen):
        if name.lower() in seen: return True
        seen.add(name.lower()); users[name] = (role, pw)
    _parse_role_lines(directory / "team-logins", "team account", {u.lower() for u in users}, add_user)
    return users

def mounted_tokens(directory, raw=None):
    tokens = {}
    def add_token(name, role, token, _seen):
        h = digest(token)
        if h in tokens: return True
        tokens[h] = (name, role)
        if raw is not None: raw.append(token)
    _parse_role_lines(directory / "api-tokens", "API token", None, add_token, ("admin", "member", "viewer", "intake"))
    return tokens
def redact(value):
    if isinstance(value, dict): return {k: redact(v) for k, v in value.items() if k not in ("key", "pem") and not any(x in k.lower() for x in ("secret", "token", "password", "private"))}
    return [redact(v) for v in value] if isinstance(value, list) else value
TICKET_ACTIONS = set("retry stop merge cancel_merge close reopen answer message fix_conflict run_ci dismiss undo".split())
MCP_TOOLS = {
    "get_state": {}, "get_ticket": {}, "get_output": {}, "get_settings": {}, "update_settings": {},
    "ticket_action": {"action": {"type": "string", "enum": sorted(TICKET_ACTIONS)}},
    "factory_control": {"action": {"type": "string", "enum": ["pause", "resume"]}},
    "eval_action": {"action": {"type": "string", "enum": ["create_case", "update_case", "create_suite", "get_suite"]}},
    "lesson_action": {"action": {"type": "string", "enum": ["list", "create", "dismiss", "promote"]}},
    "create_ticket": {"source": {"type": "string"}, "external_id": {"type": "string"}, "title": {"type": "string"},
                      "body": {"type": "string"}, "labels": {"type": "array", "items": {"type": "string"}},
                      "repo": {"type": "string"}, "mode": {"type": "string", "enum": ["triage", "queue"]}},
}
def error(status, message, fields=None):
    return jsonify(ok=False, error=message, fields=fields or {}), status

def create_app(engine, db, config, providers=None):
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    if providers is not None:
        engine.providers = providers
    directory = Path(config.get("TF_SECRETS_DIR", "/secrets"))
    users = accounts(config, directory)
    raw_tokens = []
    api_tokens = mounted_tokens(directory, raw_tokens)
    origins = {s.strip().rstrip("/").lower() for s in config.get("TF_ORIGINS", "").split(",") if s.strip().lower().startswith(("https://", "http://"))}
    origins.update(f"http://{host}:{port}" for host in ("localhost", "127.0.0.1") for port in (8080, 18590))
    allowed = {s.strip().lower() for s in config.get("TF_ALLOWED_LOGINS", "").split(",") if s.strip()}
    github_admin = config.get("TF_GITHUB_ADMIN", "").strip().lower()
    mounted_id = config.get("TF_GITHUB_CLIENT_ID", "")
    public = config.get("TF_PUBLIC_URL", "").rstrip("/")
    version = (config.get("TF_VERSION") or "").strip() or "dev"
    local_http = config.get("TF_LOCAL_HTTP") == "1"

    def cookie_flags():
        host = (request.host or "").split(":", 1)[0].lower()
        return dict(FLAGS, secure=not (local_http and host in ("localhost", "127.0.0.1")))
    secret_path = directory / "github-client-secret"
    mounted_secret = secret_path.read_text().strip() if secret_path.exists() else ""
    trace_secrets = sorted({mounted_secret, *(pw for _, pw in users.values()), *raw_tokens} - {""}, key=len, reverse=True)

    def signin(c=None):
        if providers is not None and hasattr(providers, "signin"):
            return providers.signin(c)
        configured = bool(mounted_id and mounted_secret and public)
        return dict(version=0, configured=configured, mounted=configured, disabled=False,
                    state="Mounted" if configured else "Not set up", client_id=mounted_id,
                    secret=mounted_secret, public=public,
                    callback=public + "/auth/github/callback" if public else "")

    if providers is not None and hasattr(providers, "local_admin"):
        providers.local_admin = lambda: any(role == "admin" for role, _ in users.values())
    if providers is not None and hasattr(providers, "defaults"):
        mounted = providers.defaults.setdefault("signin", {})
        for key, value in (("client_id", mounted_id), ("secret", mounted_secret), ("public", public)):
            if not mounted.get(key) and value:
                mounted[key] = value
    with db.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(74129001)")
        conn.execute(SCHEMA)
        conn.execute("ALTER TABLE web_sessions ADD COLUMN IF NOT EXISTS github_id bigint")
        conn.execute("ALTER TABLE web_sessions ADD COLUMN IF NOT EXISTS last_seen timestamptz")
        conn.execute("ALTER TABLE web_oauth ADD COLUMN IF NOT EXISTS signin_version bigint NOT NULL DEFAULT 0")

    @app.after_request
    def headers(response):
        response.headers.update({"Content-Security-Policy": CSP, "Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin"})
        if request.endpoint == "github_callback":
            response.delete_cookie(OAUTH, path="/auth/github", **cookie_flags())
            response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.errorhandler(Exception)
    def unexpected(exc):
        if isinstance(exc, HTTPException):
            return exc
        trace = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        message = f"Unhandled {type(exc).__name__} during {request.method} {request.path}\n{trace}"
        print(scrub_secrets(message, trace_secrets), file=sys.stderr, flush=True)
        return error(500, "The request could not be completed.")

    def session(sid):
        with db.connection() as conn:
            row = conn.execute("SELECT * FROM web_sessions WHERE sid=%s AND expires>now()", (sid,)).fetchone()
        if row:
            name = row["login"]
            if row["github"] is not None:
                if not signin()["configured"] or name.lower() not in allowed:
                    return None
                return dict(row, role="admin" if name.lower() == github_admin else "member", author=name)
            if name in users:
                return dict(row, role=users[name][0], author="local:" + name)

    @app.before_request
    def authorize():
        if request.endpoint in (None, "health", "ready", "asset", "login", "github_start", "github_callback"):
            return
        api = request.path == "/mcp" or request.path.startswith("/api/")
        auth = request.headers.get("Authorization", "")
        if api and any(k.lower() in ("token", "access_token", "access-token", "api_token", "api-token", "api_key") or v.startswith("tf_") for k, v in request.args.items()):
            return error(401, "Bearer token required.")
        g.token_auth = bool(api and (auth or request.path == "/mcp"))
        if g.token_auth:
            token = auth[7:] if auth.lower().startswith("bearer ") else ""
            if not token: return error(401, "Bearer token required.")
            token_hash = digest(token)
            with db.connection() as conn:
                row = conn.execute("SELECT name,role FROM web_tokens WHERE token_hash=%s", (token_hash,)).fetchone()
            name, role = (row["name"], row["role"]) if row else api_tokens.get(token_hash, (None, None))
            if not role: return error(401, "Invalid API token.")
            g.user = dict(sid="", login=name, csrf="", github=None, role=role, author=name, token_hash=token_hash)
        else:
            g.sid = digest(request.cookies.get(COOKIE, ""))
            g.user = session(g.sid)
            if not g.user: return redirect("/login", 303) if request.endpoint in ("page", "logout") else error(401, "Sign in required.")

        mutating = request.method in ("POST", "PATCH", "DELETE")
        if not g.token_auth and mutating and request.headers.get("Origin", "").lower().rstrip("/") not in origins:
            return error(403, "Cross-site request refused.")
        if mutating and not g.token_auth:
            payload = request.get_json(silent=True)
            token = request.form.get("csrf") or (payload.get("csrf", "") if isinstance(payload, dict) else "")
            if not secrets.compare_digest(str(token).encode(), g.user["csrf"].encode()):
                return error(403, "Invalid form token.")
        if g.user["role"] == "intake" and not (request.method == "POST" and request.path in ("/api/intake", "/mcp")):
            return error(403, "Intake tokens can only create intake tickets.")
        if mutating and request.endpoint != "logout" and g.user["role"] == "viewer" and (not g.token_auth or request.path.startswith("/api/")):
            return error(403, "Your account has read-only access.")
        cmd = request.view_args.get("cmd", request.endpoint)
        if cmd in ("provider_settings", "labels", "settings", "pause", "resume", "tokens", "token_revoke",
                   "repos", "repo_delete") and g.user["role"] != "admin":
            return error(403, "Administrator access is required.")

    @app.get("/healthz")
    def health():
        return Response("ok\n", mimetype="text/plain")

    @app.get("/favicon.ico")
    @app.get("/static/<file>")
    def asset(file="favicon.svg"):
        if not file.endswith((".css", ".js", ".woff2", ".svg", ".txt")):
            abort(404)
        return send_from_directory(STATIC, file)

    @app.get("/")
    @app.get("/admin")
    @app.get("/config")
    @app.get("/t/<n>")
    def page(n=None):
        return Response((STATIC / "app.html").read_bytes(), mimetype="text/html")

    def login_page(message="", status=200):
        link = '<a class="btn" href="/auth/github">Continue with GitHub</a>' if signin()["configured"] else ""
        return ((STATIC / "login.html").read_text().replace("{{github}}", link).replace("{{hidden}}", "").replace("{{error}}", message)), status

    def _redirect_login(clear_cookie=False):
        response = redirect("/login", 303)
        if clear_cookie: response.delete_cookie(COOKIE, **cookie_flags())
        return response

    def signed_in(name, token=None, ttl=43200, github=False, version=None, github_id=None):
        # Only the browser holds the random key needed to decrypt this session's GitHub token.
        key = secrets.token_hex(32)
        encrypted = Fernet(base64.urlsafe_b64encode(bytes.fromhex(key))).encrypt(token.encode()) if token else None
        account = github_id if type(github_id) is int and 0 < github_id < 2**53 else None
        with db.connection() as conn, conn.transaction():
            if github:
                conn.execute("SELECT pg_advisory_xact_lock(74129005)")
                current = signin(conn)
                if current["version"] != version or not current["configured"]:
                    return login_page("GitHub sign-in expired or was cancelled. Try again.", 400)
            conn.execute("DELETE FROM web_sessions WHERE expires<=now() OR sid=%s", (digest(request.cookies.get(COOKIE, "")),))
            conn.execute("""INSERT INTO web_sessions(sid,login,csrf,github,github_id,expires,last_seen)
                            VALUES (%s,%s,%s,%s,%s,now()+%s*interval '1 second',now())""",
                         (digest(key), name, secrets.token_hex(32), encrypted, account, ttl))
        response = redirect("/", 303)
        response.set_cookie(COOKIE, key, max_age=ttl, **cookie_flags())
        return response

    def permit(bucket, success=False, github=False):
        with db.connection() as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(74129002)")
            conn.execute("DELETE FROM web_attempts WHERE greatest(expires,locked)<=now()")
            row = conn.execute("SELECT *,locked>now() AS blocked FROM web_attempts WHERE bucket=%s", (bucket,)).fetchone()
            if row and (row["blocked"] or (github and row["attempts"] >= 20)): return False
            if success: conn.execute("DELETE FROM web_attempts WHERE bucket=%s", (bucket,))
            else:
                conn.execute("""INSERT INTO web_attempts VALUES (%s,1,now()+%s*interval '1 second',NULL)
                    ON CONFLICT(bucket) DO UPDATE SET attempts=web_attempts.attempts+1,
                    locked=CASE WHEN web_attempts.attempts>=4 AND NOT %s THEN now()+interval '1 minute' END""",
                             (bucket, 60 if github else 600, github))
            return True

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method != "POST": return login_page()
        if "Origin" in request.headers and request.headers["Origin"].lower().rstrip("/") not in origins:
            return login_page("Cross-site sign-in refused.", 403)
        name = request.form.get("username", "").strip()
        password = users.get(name, (None, ""))[1]
        valid = secrets.compare_digest(password.encode(), request.form.get("password", "").encode()) and bool(password)
        if not permit("user:" + (name if password else ""), valid): return login_page("Too many attempts. Try again later.", 429)
        return signed_in(name) if valid else login_page("Wrong username or password.", 401)

    @app.post("/logout")
    def logout():
        with db.connection() as conn: conn.execute("DELETE FROM web_sessions WHERE sid=%s", (g.sid,))
        return _redirect_login(clear_cookie=True)

    def _github_oauth_ready(bucket):
        sig = signin()
        if not sig["configured"]: abort(404)
        if not permit(bucket, github=True): return None, login_page("Too many GitHub sign-in attempts.", 429)
        return sig, None

    @app.get("/auth/github")
    def github_start():
        sig, refused = _github_oauth_ready("start")
        if refused: return refused
        state, browser, verifier = (secrets.token_hex(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        with db.connection() as conn:
            conn.execute("DELETE FROM web_oauth WHERE expires<=now()")
            conn.execute("""INSERT INTO web_oauth(state,browser,verifier,signin_version,expires)
                            VALUES (%s,%s,%s,%s,now()+interval '10 minutes')""",
                         (digest(state), digest(browser), verifier, sig["version"]))
        query = urlencode(dict(client_id=sig["client_id"], redirect_uri=sig["callback"], state=state,
                               code_challenge=challenge, code_challenge_method="S256"))
        response = redirect("https://github.com/login/oauth/authorize?" + query, 303)
        response.set_cookie(OAUTH, browser, path="/auth/github", max_age=600, **cookie_flags())
        return response

    @app.get("/auth/github/callback")
    def github_callback():
        sig, refused = _github_oauth_ready("callback")
        if refused: return refused
        with db.connection() as conn:
            row = conn.execute(
                "DELETE FROM web_oauth WHERE state=%s AND browser=%s AND expires>now() RETURNING verifier,signin_version",
                (digest(request.args.get("state", "")), digest(request.cookies.get(OAUTH, "")))).fetchone()
        code = request.args.get("code")
        if not row or not code or request.args.get("error") or row["signin_version"] != sig["version"]:
            return login_page("GitHub sign-in expired or was cancelled. Try again.", 400)
        try:
            data = dict(client_id=sig["client_id"], client_secret=sig["secret"], redirect_uri=sig["callback"],
                        code=code, code_verifier=row["verifier"])
            result = httpx.post("https://github.com/login/oauth/access_token", data=data,
                                headers={"Accept": "application/json"}).raise_for_status().json()
            token, ttl = result["access_token"], min(43200, int(result.get("expires_in", 43200)))
            if not isinstance(token, str) or not token or ttl <= 0: raise ValueError
            url = config.get("TF_GITHUB_API", "https://api.github.com").rstrip("/") + "/user"
            profile = httpx.get(url, headers={"Authorization": f"Bearer {token}"}).raise_for_status().json()
            name, account = profile["login"], profile.get("id")
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            return login_page("GitHub sign-in was refused.", 400)
        if not isinstance(name, str) or name.lower() not in allowed:
            return login_page("This GitHub account is not allowed here.", 403)
        return signed_in(name, token, ttl, github=True, version=row["signin_version"], github_id=account)

    def online():
        with db.connection() as conn:
            return [r["login"] for r in conn.execute(
                "SELECT DISTINCT login FROM web_sessions WHERE expires>now() AND last_seen>now()-interval '30 seconds' ORDER BY login")]

    # Only the shared projection is cached. Session, presence and CSRF stay per request.
    snapshot_lock = Lock()
    cached = None

    def snapshot():
        nonlocal cached
        with snapshot_lock:
            revision = engine.revision()
            if cached is None or revision != cached.revision:
                data = dict(engine.state())
                data.pop("now", None)
                tickets = [render_ticket(t) for t in data.pop("tickets")]
                encoded = app.json.dumps(tickets, separators=(",", ":"))
                cached = Snapshot(revision, data, encoded, digest(encoded))
            return cached

    @app.get("/api/state")
    def state():
        user = g.user
        if not g.token_auth:
            with db.connection() as conn:
                conn.execute("UPDATE web_sessions SET last_seen=now() WHERE sid=%s AND (last_seen IS NULL OR last_seen<now()-interval '10 seconds')", (g.sid,))
        current = snapshot()
        try:
            status = providers.status() if providers is not None else None
            missing = missing_setup(status) if status is not None else None
        except (AttributeError, KeyError):
            status, missing = None, ["tickets", "code", "model"]
        data = dict(current.shared, me=user["login"], role=user["role"], csrf=user["csrf"],
                    comment_author=user["author"], online=online(), version=version,
                    code=status.get("code", "github") if status is not None else "github")
        if missing is not None:
            data["missing_setup"] = missing
        tag = digest(current.checksum + app.json.dumps(data, sort_keys=True))
        response = (Response(status=304) if request.if_none_match.contains_weak(tag) else Response(
            app.json.dumps(dict(data, now=int(time.time())))[:-1] + ',"tickets":' + current.tickets + '}',
            mimetype="application/json"))
        response.set_etag(tag)
        return response

    @app.route("/api/providers", methods=["GET", "POST"])
    def provider_settings():
        if providers is None: return error(503, "Provider setup unavailable.")
        try:
            if request.method in ("POST", "PATCH"): providers.update(request.form)
            return jsonify(providers.status())
        except providers.invalid as exc: return error(400, str(exc))

    @app.route("/api/repos", methods=["GET", "POST"])
    def repos():
        if request.method == "GET":
            return jsonify(ok=True, primary=engine.repo, repos=engine.repos())
        data = req_data()
        if not isinstance(data, dict): return error(400, "Invalid JSON payload.")
        labels = data.get("labels")
        if isinstance(labels, str):
            try: labels = json.loads(labels)
            except (ValueError, RecursionError): return error(400, "Invalid labels.")
        if labels is not None and (not isinstance(labels, list)
                                   or not all(isinstance(v, str) and v.strip() for v in labels)):
            return error(400, "Invalid labels.")
        try:
            row, created = engine.upsert_repo(data.get("repo"), data.get("agent_image", ""), labels)
        except (ValueError, RuntimeError) as exc: return error(400, str(exc))
        except BlockingIOError: return error(409, "Someone is already acting on this. Refresh before trying again.")
        return jsonify(ok=True, repo=row, created=created), (201 if created else 200)

    @app.post("/api/repos/delete")
    @app.delete("/api/repos/<path:repo>")
    def repo_delete(repo=None):
        if repo is None:
            data = req_data()
            if not isinstance(data, dict): return error(400, "Invalid JSON payload.")
            repo = data.get("repo")
        try:
            deleted = engine.delete_repo(repo)
        except ValueError as exc: return error(400, str(exc))
        except BlockingIOError: return error(409, "Someone is already acting on this. Refresh before trying again.")
        if not deleted: return error(404, "Repository not found.")
        return jsonify(ok=True)

    @app.get("/api/labels")
    def labels():
        try: return jsonify(engine.label_options())
        except (ValueError, RuntimeError): return error(503, "Ticket labels unavailable.")

    @app.get("/api/settings")
    def settings(): return jsonify(engine.settings())

    @app.get("/api/config")
    def config_view():
        s, src = engine.settings(), getattr(engine, "ticket_source", None)
        keys = ("repo", "base_branch", "labels", "spend_limit_usd", "max_concurrent", "check_timeout_s", "step_timeout_s",
                "auto_merge_level", "auto_ci", "repair_ci", "repair_conflicts", "default_model", "model_provider",
                "workflow", "workflow_steps", "workflow_error")
        data = {k: s[k] for k in keys if k in s}
        data["version"] = version
        if isinstance(src, str): data["ticket_source"] = src
        return jsonify(scrub_secrets(redact(data), trace_secrets))

    def output_page(ticket, after):
        lines = engine.output(ticket, after)
        return dict(lines=lines, next=max((line["seq"] for line in lines), default=after))

    @app.get("/api/output")
    def output():
        ticket = number(request.args.get("ticket"))
        if not ticket: return error(400, "A ticket number is required.")
        return jsonify(output_page(ticket, number(request.args.get("after"), 0)))

    @app.get("/api/runs/<int:ticket>/<int:run>/trace")
    def run_trace(ticket, run):
        if g.user["role"] == "viewer":
            return error(403, "Your account has read-only access.")
        with db.connection() as conn:
            row = conn.execute("""
                WITH runs AS (SELECT run FROM logs WHERE ticket=%(ticket)s GROUP BY run
                              UNION SELECT id FROM jobs WHERE ticket=%(ticket)s),
                     ordinals AS (SELECT run, (data->>'run')::bigint + 1 - row_number() OVER (ORDER BY run DESC) AS ordinal
                                  FROM runs JOIN inbox ON number=%(ticket)s)
                SELECT o.ordinal, o.run AS run_id, inbox.data, j.spent, j.result
                FROM ordinals o JOIN inbox ON number=%(ticket)s LEFT JOIN jobs j ON j.id=o.run
                WHERE o.ordinal=%(run)s
            """, dict(ticket=ticket, run=run)).fetchone()
            if not row:
                return error(404, "Run trace not found.")
            logs = conn.execute("SELECT seq, at, kind, body AS text FROM logs WHERE ticket=%s AND run=%s ORDER BY seq",
                                (ticket, row["run_id"])).fetchall()
        data, res = row["data"] or {}, row["result"] or {}
        pick = lambda key: res[key] if res.get(key) is not None else data.get(key)
        history = next((x for x in data.get("run_history") or [] if x.get("run") == row["ordinal"]), {})
        hist_review = {"verdict": history["verdict"]} if history.get("verdict") else None
        tested = pick("tested") or []
        checks = res["checks"] if res.get("checks") is not None else [
            item for item in tested if isinstance(item, str) and item.startswith("ran `")]
        keys = ("number", "title", "body", "ticket_url", "identifier", "started_by", "created_at",
                "updated_at", "run", "status", "cost_usd", "tested", "impact", "run_history", "impact_reasons", "review")
        ticket_data = {k: data[k] for k in keys if data.get(k) is not None}
        if history:
            ticket_data.update({k: history.get(k) for k in ("status", "cost_usd", "impact")}, review=hist_review)
        cost = history.get("cost_usd") if history else (data["cost_usd"] if data.get("cost_usd") is not None else row["spent"])
        trace = {"ticket": ticket_data, "run": row["ordinal"], "logs": [dict(line) for line in logs],
                 "checks": checks, "tested": tested, "impact": history.get("impact") if history else pick("impact"),
                 "impact_reasons": pick("impact_reasons"), "review": hist_review if history else pick("review"),
                 "cost_usd": cost, "spend": row["spent"],
                 "status": history.get("status") if history else (res.get("status") or data.get("status"))}
        return jsonify(scrub_secrets(redact(trace), trace_secrets))

    def audit(action, ids, outcome):
        user = g.user
        with db.connection() as conn:
            conn.execute("INSERT INTO web_audit(actor,github,action,tickets,outcome) VALUES (%s,%s,%s,%s,%s)", (user["login"], user["github"] is not None, action, ids, outcome))

    def req_data():
        return (request.get_json(silent=True) if request.is_json else request.form.to_dict()) or {}

    def eval_body():
        data = dict(req_data())
        for key in ("cases", "variants", "held_out_files"):
            if isinstance(data.get(key), str):
                try: data[key] = json.loads(data[key])
                except (ValueError, RecursionError): pass
        return data

    def lesson_ids(data):
        raw = data.get("ids", data.get("lesson_ids"))
        if isinstance(raw, str):
            try: parsed = json.loads(raw)
            except (ValueError, RecursionError): parsed = raw.split(",")
            raw = parsed if isinstance(parsed, list) else [raw]
        ids = [number(x) for x in raw if str(x).strip()] if isinstance(raw, list) else []
        if not ids or None in ids: raise ValueError("Choose at least one lesson.")
        return list(dict.fromkeys(ids))

    def eval_ok(fn, status=400):
        try: return jsonify(ok=True, **fn())
        except ValueError as exc: return error(status, str(exc))
        except BlockingIOError: return error(409, "Someone is already acting on this. Refresh before trying again.")

    for route, methods, fn, extra in (
        ("/api/evals/cases", ["POST"], lambda: {"case": engine.eval_case(eval_body(), g.user["login"])}, {}),
        ("/api/evals/cases/<int:case_id>", ["PATCH"],
         lambda case_id: {"case": engine.update_eval_case(case_id, eval_body(), g.user["login"])}, {}),
        ("/api/evals/suites/<int:suite_id>", ["GET"],
         lambda suite_id: engine.eval_suite_results(suite_id), {"status": 404}),
        ("/api/lessons/<int:lesson_id>", ["PATCH"],
         lambda lesson_id: {"lesson": engine.update_lesson(lesson_id, eval_body(), g.user["login"])}, {}),
        ("/api/lessons/<int:lesson_id>/promote", ["POST"],
         lambda lesson_id: {"lesson": engine.promote_lesson(lesson_id, g.user["login"], eval_body().get("label", ""))}, {}),
        ("/api/lessons/promote", ["POST"],
         lambda: {"lessons": engine.promote_lessons(lesson_ids(eval_body()), g.user["login"], eval_body().get("label", ""))}, {}),
    ):
        app.add_url_rule(route, endpoint=route, methods=methods,
                         view_func=lambda _fn=fn, _ex=extra, **kw: eval_ok(lambda: _fn(**kw), **_ex))

    @app.route("/api/evals/suites", methods=["POST", "GET"])
    def eval_suites():
        if request.method == "GET": return jsonify(ok=True, suites=engine.eval_suites())
        if g.user["role"] != "admin": return error(403, "Administrator access is required.")
        return eval_ok(lambda: {"suite": engine.eval_suite(eval_body(), g.user["login"])})

    @app.route("/api/lessons", methods=["GET", "POST"])
    def lessons():
        if request.method == "GET": return jsonify(ok=True, lessons=engine.lessons())
        return eval_ok(lambda: {"lesson": engine.create_lesson(eval_body(), g.user["login"])})

    @app.route("/api/tokens", methods=["GET", "POST"])
    def tokens():
        if request.method in ("POST", "PATCH"):
            data = req_data()
            name, role = str(data.get("name", "")).strip(), str(data.get("role", "")).strip()
            if not name or len(name) > 100 or role not in {"viewer", "member", "admin", "intake"}:
                return error(400, "Enter a token name and choose a valid role.")
            token = "tf_" + secrets.token_urlsafe(24)
            with db.connection() as conn:
                conn.execute("INSERT INTO web_tokens(token_hash,name,role) VALUES (%s,%s,%s)", (digest(token), name, role))
            audit("create_token", [0], "ok")
            return jsonify(ok=True, id=digest(token), token=token, name=name, role=role)
        with db.connection() as conn:
            rows = conn.execute( "SELECT token_hash,token_hash AS id,name,role,created FROM web_tokens ORDER BY created,name").fetchall()
        mounted = [dict(id=h, token_hash=h, name=n, role=r, created=None, mounted=True) for h, (n, r) in api_tokens.items()]
        return jsonify(ok=True, tokens=[dict(r, mounted=False) for r in rows] + mounted)

    @app.post("/api/tokens/revoke")
    def token_revoke():
        data = req_data()
        key = str(data.get("id") or data.get("token_hash") or data.get("token") or data.get("name") or "").strip()
        key = digest(key) if key.startswith("tf_") else key
        with db.connection() as conn:
            deleted = conn.execute("DELETE FROM web_tokens WHERE token_hash=%s OR name=%s", (key, key)).rowcount
        if not deleted: return error(404, "Token not found.")
        audit("revoke_token", [0], "ok")
        return jsonify(ok=True)
    def run_intake(data, role, actor):
        if role == "viewer":
            raise PermissionError("Your account has read-only access.")
        mode = "triage" if role == "intake" else data.get("mode", "triage")
        labels = data.get("labels")
        if isinstance(labels, str):
            try: labels = json.loads(labels)
            except (ValueError, RecursionError): labels = [x.strip() for x in labels.split(",") if x.strip()]
        repo = data.get("repo")
        if repo is not None and not isinstance(repo, str):
            raise ValueError("Enter a valid repository.")
        extra = {"repo": repo} if repo is not None else {}
        return engine.intake(data.get("source"), data.get("external_id"), data.get("title"),
                             data.get("body", ""), actor, labels=labels, mode=mode, **extra)

    @app.post("/api/intake")
    def intake_route():
        data = req_data()
        if not isinstance(data, dict): return error(400, "Invalid JSON payload.")
        try: result = run_intake(data, g.user["role"], g.user["login"])
        except PermissionError as exc: return error(403, str(exc))
        except ValueError as exc: return error(400, str(exc))
        except BlockingIOError: return error(409, "Someone is already acting on this. Refresh before trying again.")
        ticket = render_ticket(result["ticket"]) if isinstance(result.get("ticket"), dict) else result.get("ticket")
        num = ticket["number"] if isinstance(ticket, dict) and ticket.get("number") else 0
        audit("intake", [num], "duplicate" if result.get("duplicate") else "ok")
        return jsonify(ok=True, **dict(result, ticket=ticket)), (201 if result.get("created") else 200)

    fail = lambda status, message, key=None: (status, {"ok": False, "error": message, "fields": {key: message} if key else {}})
    def perform(cmd, fields, n=None, token=None, raw=None):
        ticket = None
        if cmd != "settings":
            fields = {k: v for k, v in fields.items() if k in {"number", "sha", "text", "id", "t", "tickets"}}
        else:
            fields = {k: v for k, v in fields.items() if k != "csrf"}
        if cmd == "settings":
            if "labels" in fields and isinstance(fields["labels"], str):
                try: fields["labels"] = json.loads(fields["labels"])
                except (ValueError, RecursionError): return fail(400, "Invalid labels.")
            problem = validate_settings(fields, config["TF_REPO"])
            if problem: return fail(200, problem[1], problem[0])
        elif cmd in ("dismiss", "undo"):
            raw = raw if raw is not None else (n if n is not None else fields.get("t", fields.get("tickets", fields.get("number", ""))))
            raw = ",".join(str(x) for x in raw) if isinstance(raw, list) else str(raw)
            tickets = list(dict.fromkeys(number(s) for s in raw.split(",") if s.strip()))
            if not tickets or None in tickets or len(tickets) > 500 or (n is not None and not number(n)):
                return fail(400, "Provide between 1 and 500 positive ticket numbers.")
            fields = {"tickets": tickets}
        elif cmd not in ("pause", "resume"):
            raw = raw if raw is not None else (n if n is not None else fields.get("t", fields.get("number", "")))
            ticket = number(fields.get("number", raw) if cmd == "message" else raw)
            if not ticket: return fail(400, "A ticket number is required.")
            if cmd in ("merge", "close", "fix_conflict") and not str(fields.get("sha", "")).strip():
                return fail(400, "A commit id is required.")
        user, github, outcome = g.user, g.user["github"] is not None, "error"
        try:
            if github:
                key = base64.urlsafe_b64encode(bytes.fromhex(request.cookies[COOKIE]))
                token = Fernet(key).decrypt(user["github"]).decode()
            try:
                gid = user.get("github_id")
                extra = {"github_id": gid} if github and type(gid) is int and 0 < gid < 2**53 else {}
                result = engine.action(cmd, ticket, fields, user["login"], token=token, **extra)
            except ValueError as exc: return fail(200, str(exc))
            except BlockingIOError:
                outcome = "conflict"
                return fail(409, "Someone is already acting on this. Refresh before trying again.")
            outcome = "ok"
            if isinstance(result.get("ticket"), dict):
                result = dict(result, ticket=render_ticket(result["ticket"]))
            return 200, dict(result, ok=True)
        finally:
            audit(cmd, fields["tickets"] if cmd in ("dismiss", "undo") else [ticket or 0], outcome)
    def action(cmd, n=None):
        fields = req_data()
        status, data = perform(cmd, fields if isinstance(fields, dict) else {}, n=n, raw=n or request.args.get("t"))
        return jsonify(data), status

    for route in ("settings", "stop", "merge", "merge/cancel", "close", "reopen", "answer", "message", "fix-conflict", "retry", "pause", "resume", "dismiss", "undismiss"):
        cmd = {"merge/cancel": "cancel_merge", "undismiss": "undo"}.get(route, route.replace("-", "_"))
        app.add_url_rule("/api/" + route, view_func=action, defaults={"cmd": cmd}, methods=["POST"])
    for cmd in ("dismiss", "run_ci"):
        app.add_url_rule("/tickets/<n>/" + cmd.replace("_", "-"), view_func=action, defaults={"cmd": cmd}, methods=["POST"])

    def rpc(rid, result=None, error=None):
        return jsonify(jsonrpc="2.0", id=rid, **({"error": error} if error else {"result": result}))

    def _require_role(role, minimum):
        ranks = {"intake": -1, "viewer": 0, "member": 1, "admin": 2}
        if ranks[role] < ranks[minimum]:
            msg = ("Intake tokens can only call create_ticket." if role == "intake"
                   else "Your account has read-only access." if role == "viewer"
                   else "Administrator access is required.")
            raise PermissionError(msg)

    def tool(name, args, role):
        if role == "intake" and name != "create_ticket":
            raise PermissionError("Intake tokens can only call create_ticket.")
        if name == "create_ticket":
            return dict(ok=True, **run_intake(args, role, g.user["login"]))
        if name == "get_state":
            state = {k: v for k, v in engine.state().items() if k != "now"}
            return dict(state, tickets=[t for t in state.get("tickets", []) if not args.get("status") or t.get("status") == args["status"]])
        if name == "get_ticket":
            n = number(args.get("number", args.get("ticket")))
            ticket = next((t for t in engine.state().get("tickets", []) if t.get("number") == n), None) if n else None
            if not ticket: raise ValueError("A valid ticket number is required.")
            return ticket
        if name == "get_output":
            n = number(args.get("ticket", args.get("number")))
            if not n: raise ValueError("A ticket number is required.")
            return output_page(n, number(args.get("after"), 0) if args.get("after") is not None else 0)
        if name == "get_settings":
            _require_role(role, "admin")
            settings, status = dict(engine.settings()), redact(providers.status()) if providers is not None else {}
            return dict(settings, settings=settings, providers=status, provider_status=status)
        if name in ("eval_action", "lesson_action"):
            cmd, login = str(args.get("action") or "").replace("-", "_"), g.user["login"]
            key_id = number(args.get("id", args.get("case_id" if name == "eval_action" else "lesson_id")))
            ops = ({
                "create_case": ("member", lambda: {"case": engine.eval_case(args, login)}),
                "update_case": ("member", lambda: {"case": engine.update_eval_case(key_id, args, login)}),
                "create_suite": ("admin", lambda: {"suite": engine.eval_suite(args, login)}),
                "get_suite": ("viewer", lambda: engine.eval_suite_results(number(args.get("id", args.get("suite_id"))))),
            } if name == "eval_action" else {
                "list": ("viewer", lambda: {"lessons": engine.lessons()}),
                "create": ("member", lambda: {"lesson": engine.create_lesson(args, login)}),
                "dismiss": ("member", lambda: {"lesson": engine.update_lesson(key_id, dict(args, status="dismissed"), login)}),
                "promote": ("member", lambda: {"lesson": engine.promote_lesson(key_id, login, args.get("label", ""))}),
            })
            if cmd not in ops: raise ValueError(f"Invalid {name.split('_')[0]} action.")
            _require_role(role, ops[cmd][0])
            return dict(ok=True, **ops[cmd][1]())
        if name == "ticket_action":
            _require_role(role, "member")
            cmd = str(args.get("action") or "").replace("-", "_")
            if cmd not in TICKET_ACTIONS: raise ValueError("Invalid ticket action.")
            fields = {k: v for k, v in args.items() if k in ("number", "sha", "text", "id", "t", "tickets")}
            status, result = perform(cmd, fields, raw=args.get("ticket", args.get("number", args.get("t"))))
        elif name == "factory_control":
            _require_role(role, "admin")
            cmd = str(args.get("action") or "")
            if cmd not in ("pause", "resume"): raise ValueError("Invalid factory action.")
            status, result = perform(cmd, {})
        else:
            _require_role(role, "admin")
            status, result = perform("settings", dict(args["settings"] if isinstance(args.get("settings"), dict) else args))
        if status >= 400 or not result.get("ok"): raise ValueError(result.get("error", "Invalid request."))
        return result

    @app.post("/mcp")
    def mcp():
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0" or not isinstance(data.get("method"), str):
            return rpc(data.get("id") if isinstance(data, dict) else None, error={"code": -32602, "message": "Invalid request."})
        rid, method, params = data.get("id"), data["method"], data.get("params") or {}
        if method.startswith("notifications/"): return Response(status=202)
        if method == "initialize":
            return rpc(rid, {"protocolVersion": params.get("protocolVersion", "2025-03-26") if isinstance(params, dict) else "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "tiny-factory", "version": version}})
        if method == "tools/list":
            items = {k: v for k, v in MCP_TOOLS.items() if g.user["role"] != "intake" or k == "create_ticket"}
            return rpc(rid, {"tools": [{"name": k, "description": k.replace("_", " ").capitalize(), "inputSchema": {"type": "object", "properties": p}} for k, p in items.items()]})
        if method != "tools/call": return rpc(rid, error={"code": -32601, "message": "Method not found."})
        if not isinstance(params, dict) or not isinstance(params.get("name"), str) or not isinstance(params.get("arguments") or {}, dict):
            return rpc(rid, error={"code": -32602, "message": "Invalid parameters."})
        name, args = params["name"], params.get("arguments") or {}
        if name not in MCP_TOOLS: return rpc(rid, error={"code": -32601, "message": "Unknown tool."})
        try: return rpc(rid, {"content": [{"type": "text", "text": json.dumps(tool(name, args, g.user["role"]))}], "isError": False})
        except PermissionError as exc: return rpc(rid, error={"code": -32601, "message": str(exc)})
        except ValueError as exc: return rpc(rid, error={"code": -32602, "message": str(exc)})
        except Exception: return rpc(rid, error={"code": -32603, "message": "Internal error."})

    return app
