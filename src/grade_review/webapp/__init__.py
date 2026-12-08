"""Grade review web app: one page for course directors, the XO and the Dept Head.

Course directors pick their percentage column, upload the CAR and get the roll-up
PDF + gradebook CSV in seconds; the XO and Dept Head approve in parallel. Run with
`grade-review serve`.
"""

from __future__ import annotations

import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from flask import (Flask, abort, flash, g, redirect, render_template, request, send_file, session,
                   url_for)

from ..bb_auth import get_client
from ..blackboard import BlackboardError, SessionExpired
from ..config import Config
from ..sync import collect
from . import service
from .service import DH, XO, ReviewError, User
from .store import STATUSES, Store

BB_EXPIRED = ("Blackboard login has expired. The administrator needs to run "
              "`grade-review login` on the app's computer, then try again.")


class Blackboard:
    """One shared Blackboard session (the administrator's), re-used across requests."""

    def __init__(self, factory: Callable[[], object]):
        self._factory = factory
        self._client = None
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._client is None:
                self._client = self._factory()
            return self._client

    def reset(self) -> None:
        with self._lock:
            self._client = None


def create_app(cfg: Config, *, bb_factory: Callable[[], object] | None = None,
               collector: Callable = collect, storage_dir: Path | None = None) -> Flask:
    storage = Path(storage_dir or cfg.app.storage_dir or cfg.data_dir / "app")
    storage.mkdir(parents=True, exist_ok=True)
    store = Store(storage / "review.db")
    bb = Blackboard(bb_factory or (lambda: get_client(cfg, interactive=False)))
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
                "XO": XO, "DH": DH, "role_titles": service.ROLE_TITLES}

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
        try:
            return fn(bb.get())
        except SessionExpired:
            bb.reset()
            raise ReviewError(BB_EXPIRED)
        except BlackboardError as e:
            raise ReviewError(f"Blackboard error: {e}")

    # ---- pages -----------------------------------------------------------------------
    @app.route("/")
    def dashboard():
        user: User = g.user
        courses = [c for c in store.courses() if user.can_view(c)]
        status = request.args.get("status", "")
        counts = {s: sum(1 for c in courses if c.status == s) for s in STATUSES}
        waiting = [c for c in courses if user.waiting_on_me(c)]
        shown = [c for c in courses if not status or c.status == status]
        return render_template("dashboard.html", courses=shown, counts=counts, status=status,
                               waiting=waiting, total=len(courses))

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
            service.confirm(store, c, g.user)
            flash("Confirmed. The XO and Dept Head can now review it.", "ok")
        except ReviewError as e:
            flash(str(e), "error")
        return redirect(url_for("course", course_id=c.id))

    @app.route("/course/<int:course_id>/decide", methods=["POST"])
    def decide(course_id: int):
        c = course_or_404(course_id)
        try:
            service.decide(store, c, g.user, request.form.get("role", ""),
                           request.form.get("decision") == "approve", request.form.get("comment", ""))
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
        path = (storage / rel).resolve()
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

    @app.errorhandler(413)
    def too_big(_e):
        flash("That file is too large (25 MB limit).", "error")
        return redirect(request.referrer or url_for("dashboard"))

    return app
