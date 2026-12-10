"""Grade review web app: one page for course directors, the XO and the Dept Head.

Course directors pick their percentage column, upload the CAR and get the roll-up
PDF + gradebook CSV in seconds; the XO and Dept Head approve in parallel. Run with
`grade-review serve`.
"""

from __future__ import annotations

import ipaddress
import logging
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import requests
from flask import (Flask, abort, flash, g, redirect, render_template, request, send_file, session,
                   url_for)
from werkzeug.exceptions import HTTPException

from ..bb_auth import browser_login, saved_client
from ..blackboard import BlackboardError, SessionExpired
from ..config import Config
from ..sync import collect
from . import service
from .service import DH, XO, ReviewError, User
from .store import STATUSES, Store

log = logging.getLogger(__name__)

BB_EXPIRED = ("The app's Blackboard sign-in has expired. An administrator needs to sign in to "
              "Blackboard again (banner at the top of the page), then try again.")
BB_UNREACHABLE = "Couldn't reach Blackboard. Check the network connection and try again in a minute."
UNEXPECTED = "Something went wrong talking to Blackboard. Nothing was saved; try again."

# Connection states shown in the banner.
UNKNOWN, CONNECTED, EXPIRED, SIGNING_IN = "unknown", "connected", "expired", "signing-in"


class Blackboard:
    """One shared Blackboard session (the administrator's), re-used across requests.

    Also tracks whether it last worked, so pages can say so, and runs the admin's
    browser sign-in in the background.
    """

    def __init__(self, factory: Callable[[], object]):
        self._factory = factory
        self._client = None
        self._lock = threading.Lock()
        self.state = UNKNOWN
        self.message = ""
        self._login_thread: threading.Thread | None = None

    def get(self):
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            return self._client

    def ok(self) -> None:
        if self.state != SIGNING_IN:
            self.state, self.message = CONNECTED, ""

    def expired(self) -> None:
        with self._lock:
            self._client = None
        if self.state != SIGNING_IN:
            self.state = EXPIRED

    def signing_in(self) -> bool:
        return self._login_thread is not None and self._login_thread.is_alive()

    def start_login(self, login: Callable[[], object]) -> bool:
        """Run `login` (opens a browser) in the background. False if one is already running."""
        with self._lock:
            if self.signing_in():
                return False
            self.state, self.message = SIGNING_IN, ""

            def run():
                try:
                    client = login()
                except Exception as e:  # noqa: BLE001 - surface any failure in the banner
                    log.warning("Blackboard sign-in failed: %s", e)
                    with self._lock:
                        self.state, self.message = EXPIRED, str(e) or e.__class__.__name__
                    return
                with self._lock:
                    self._client = client
                    self.state, self.message = CONNECTED, ""

            self._login_thread = threading.Thread(target=run, name="bb-login", daemon=True)
            self._login_thread.start()
            return True


def create_app(cfg: Config, *, bb_factory: Callable[[], object] | None = None,
               collector: Callable = collect, storage_dir: Path | None = None) -> Flask:
    storage = Path(storage_dir or cfg.app.storage_dir or cfg.data_dir / "app")
    storage.mkdir(parents=True, exist_ok=True)
    store = Store(storage / "review.db")
    bb = Blackboard(bb_factory or (lambda: saved_client(cfg)))
    columns_cache: dict[int, tuple[float, list[str]]] = {}

    app = Flask(__name__)
    key_file = storage / "secret_key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32), encoding="utf-8")
    app.secret_key = key_file.read_text(encoding="utf-8").strip()
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=cfg.app.auth == "header",
        MAX_CONTENT_LENGTH=25 * 1024 * 1024,
    )
    app.extensions["grade_review"] = {"store": store, "storage": storage, "bb": bb}

    # ---- identity ---------------------------------------------------------------
    def current_email() -> str:
        if cfg.app.auth == "header":
            return (request.headers.get(cfg.app.user_header) or "").strip().lower()
        return session.get("email", "")

    @app.before_request
    def load_user():
        g.user = None
        email = current_email()
        if email:
            g.user = User.for_email(email, cfg)
        if request.endpoint in ("login", "static"):
            return None
        if g.user is None:
            if cfg.app.auth == "header":
                abort(401)
            return redirect(url_for("login", next=request.full_path))
        if request.method == "POST":
            sent = request.form.get("csrf", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
                abort(400, "Form expired. Go back, refresh the page and try again.")
        return None

    @app.after_request
    def no_cache(resp):
        # Pages and files show student grades: never let a browser or proxy keep a copy.
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["X-Frame-Options"] = "SAMEORIGIN"
        return resp

    @app.template_filter("when")
    def when(iso: str) -> str:
        """UTC timestamp -> this computer's local time, e.g. 'Dec 7, 2026 23:25'."""
        if not iso:
            return ""
        try:
            dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone()
        except ValueError:
            return iso
        return f"{dt:%b} {dt.day}, {dt:%Y %H:%M}"

    @app.context_processor
    def template_globals():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return {"csrf": session["csrf"], "user": g.get("user"), "auth_mode": cfg.app.auth,
                "XO": XO, "DH": DH, "role_titles": service.ROLE_TITLES,
                "bb_state": bb.state, "bb_message": bb.message, "can_sign_in": can_sign_in()}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if cfg.app.auth != "dev":
            abort(404)
        if request.method == "POST":
            if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
                abort(400)
            email = request.form.get("email", "").strip().lower()
            if "@" not in email:
                flash("Enter an email address.", "error")
            else:
                session["email"] = email
                nxt = request.args.get("next") or ""
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("dashboard"))
        people = sorted(set(cfg.app.admins + cfg.app.xo + cfg.app.dept_heads +
                            [e for c in store.courses() for e in c.director_list]))
        return render_template("login.html", people=people)

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login") if cfg.app.auth == "dev" else url_for("dashboard"))

    # ---- helpers ------------------------------------------------------------------
    def course_or_404(course_id: int):
        c = store.course(course_id)
        if c is None or not g.user.can_view(c):
            abort(404)
        return c

    def blackboard_call(fn):
        """Run fn(client); turn every Blackboard/network failure into a ReviewError for the user."""
        try:
            result = fn(bb.get())
        except ReviewError:
            raise
        except SessionExpired:
            bb.expired()
            raise ReviewError(BB_EXPIRED)
        except BlackboardError as e:
            raise ReviewError(f"Blackboard error: {e}")
        except requests.RequestException as e:
            log.warning("Blackboard unreachable: %s", e)
            raise ReviewError(BB_UNREACHABLE)
        except Exception:
            log.exception("Unexpected error during a Blackboard call")
            raise ReviewError(UNEXPECTED)
        bb.ok()
        return result

    def can_sign_in() -> bool:
        """The sign-in browser opens on the app's own computer, so only offer it to an admin sitting there."""
        user = g.get("user")
        if not user or not user.admin:
            return False
        try:
            return ipaddress.ip_address(request.remote_addr or "").is_loopback
        except ValueError:
            return False

    # ---- pages -----------------------------------------------------------------------
    @app.route("/")
    def dashboard():
        user: User = g.user
        courses = [c for c in store.courses() if user.can_view(c)]
        status = request.args.get("status", "")
        counts = {s: sum(1 for c in courses if c.status == s) for s in STATUSES}
        waiting = [c for c in courses if user.waiting_on_me(c)]
        shown = [c for c in courses if not status or c.status == status]
        no_director = sum(1 for c in courses if not c.director_list)
        return render_template("dashboard.html", courses=shown, counts=counts, status=status,
                               waiting=waiting, total=len(courses), no_director=no_director,
                               known_people=service.known_people(courses) if user.admin else [])

    @app.route("/course/<int:course_id>")
    def course(course_id: int):
        c = course_or_404(course_id)
        return render_template("course.html", c=c, events=store.events(c.id),
                               can_build=g.user.can_build(c), can_confirm=g.user.can_confirm(c),
                               decision_roles=g.user.decision_roles(c))

    @app.route("/course/<int:course_id>/columns")
    def columns(course_id: int):
        c = course_or_404(course_id)
        cached = columns_cache.get(c.id)
        if cached and time.time() - cached[0] < 600:
            return {"columns": cached[1]}
        try:
            names = blackboard_call(lambda client: service.gradebook_column_names(client, c))
        except ReviewError as e:
            return {"columns": [], "error": str(e)}
        columns_cache[c.id] = (time.time(), names)
        return {"columns": names}

    @app.route("/course/<int:course_id>/build", methods=["POST"])
    def build(course_id: int):
        c = course_or_404(course_id)
        upload = request.files.get("car")
        car = (upload.filename, upload.read()) if upload and upload.filename else None
        try:
            blackboard_call(lambda client: service.build(
                store, storage, client, cfg, c, g.user,
                request.form.get("percent_column", ""), request.form.get("comments", ""), car))
            flash("Roll-up built. Review the PDF and CSV, then confirm.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("course", course_id=c.id))

    @app.route("/course/<int:course_id>/confirm", methods=["POST"])
    def confirm(course_id: int):
        c = course_or_404(course_id)
        try:
            service.confirm(store, c, g.user, storage)
            flash("Confirmed. The XO and Dept Head can now review it.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("course", course_id=c.id))

    @app.route("/course/<int:course_id>/decide", methods=["POST"])
    def decide(course_id: int):
        c = course_or_404(course_id)
        try:
            service.decide(store, c, g.user, request.form.get("role", ""),
                           request.form.get("decision") == "approve", request.form.get("comment", ""), storage)
            flash("Decision recorded.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("course", course_id=c.id))

    @app.route("/course/<int:course_id>/file/<kind>")
    def course_file(course_id: int, kind: str):
        c = course_or_404(course_id)
        rel = {"pdf": c.pdf_file, "csv": c.csv_file, "car": c.car_file}.get(kind)
        if not rel:
            abort(404)
        path = service.stored_path(storage, rel).resolve()
        if storage.resolve() not in path.parents or not path.exists():
            abort(404)
        return send_file(path, as_attachment=kind == "csv", download_name=path.name,
                         mimetype={"pdf": "application/pdf", "car": "application/pdf"}.get(kind, "text/csv"))

    @app.route("/admin/refresh", methods=["POST"])
    def refresh():
        if not g.user.admin:
            abort(403)
        try:
            added, updated, gone = blackboard_call(
                lambda client: service.refresh_courses(store, client, cfg, g.user.email, collector))
            flash(f"Courses refreshed from Blackboard: {added} added, {updated} updated, "
                  f"{gone} no longer current.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("dashboard"))

    @app.route("/admin/course/<int:course_id>/director", methods=["POST"])
    def set_director(course_id: int):
        if not g.user.admin:
            abort(403)
        c = course_or_404(course_id)
        try:
            if "email" in request.form:        # typed in: the course has no Blackboard instructors
                names = service.enter_course_director(store, cfg, c, request.form.get("name", ""),
                                                      request.form.get("email", ""), g.user.email)
            else:
                names = service.set_course_director(store, cfg, c, request.form.get("director", ""), g.user.email)
            flash(f"{c.course_key}: course director set to {names}. Saved in config.toml, "
                  "so refreshing from Blackboard keeps it.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("dashboard", status=request.form.get("status") or None))

    @app.route("/admin/blackboard/sign-in", methods=["POST"])
    def bb_sign_in():
        if not can_sign_in():
            abort(403)
        if bb.start_login(lambda: browser_login(cfg)):
            flash("A Blackboard window has opened on this computer. Sign in there; "
                  "this page updates by itself when you're done.", "ok")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/admin/blackboard/check", methods=["POST"])
    def bb_check():
        if not g.user.admin:
            abort(403)
        try:
            blackboard_call(lambda client: client.whoami(cfg.blackboard.username))
            flash("Blackboard is connected.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(request.referrer or url_for("dashboard"))

    @app.route("/admin/blackboard/status")
    def bb_status():
        return {"state": bb.state, "message": bb.message}

    @app.errorhandler(413)
    def too_big(_e):
        flash("That file is too large (25 MB limit).", "error")
        return redirect(request.referrer or url_for("dashboard"))

    @app.errorhandler(HTTPException)
    def http_error(e: HTTPException):
        titles = {400: "Request problem", 401: "Not signed in", 403: "Not allowed",
                  404: "Not found", 405: "Not allowed"}
        return render_template("error.html", code=e.code, title=titles.get(e.code, e.name),
                               message=e.description), e.code

    @app.errorhandler(Exception)
    def unexpected(e: Exception):
        if isinstance(e, HTTPException):
            return http_error(e)
        log.exception("Unhandled error on %s %s", request.method, request.path)
        return render_template("error.html", code=500, title="Something went wrong",
                               message="The app hit an unexpected error. Nothing was changed. "
                                       "Go back and try again; if it keeps happening, tell the administrator."), 500

    return app
