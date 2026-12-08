"""Configuration loading (config.toml) and local data paths."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path

# Local, per-user storage for the browser profile, Blackboard cookies and the
# Microsoft token cache. Deliberately outside the repo: these are credentials.
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "grade_review"


@dataclass
class BlackboardConfig:
    base_url: str
    username: str
    browser: str = "chrome"
    course_discovery: str = "memberships"
    include_pattern: str = ""
    exclude_pattern: str = ""
    instructor_roles: list[str] = field(default_factory=lambda: ["Instructor"])
    course_director_role: str = ""
    course_group_pattern: str = ""
    current_grace_days: int = 45      # courses stay 'current' this long after they end
    subject_aliases: dict[str, str] = field(default_factory=dict)
    course_key_overrides: dict[str, str] = field(default_factory=dict)
    term_codes: dict[str, list] = field(default_factory=dict)
    # Gradebook columns (exact names, case-insensitive). The letter column is department-wide;
    # the percentage column is named by each course director on their tracker row, and this
    # value is only a fallback (blank = require it on the row).
    letter_column_name: str = "Overall Grade"
    percent_column_name: str = ""

    def __post_init__(self) -> None:
        self.base_url = self.base_url.rstrip("/")
        if self.course_discovery not in ("memberships", "term"):
            raise ValueError("blackboard.course_discovery must be 'memberships' or 'term'")
        if self.browser not in ("chrome", "edge"):
            raise ValueError("blackboard.browser must be 'chrome' or 'edge'")


@dataclass
class SharePointConfig:
    # No app registration: the "Grade Review Files" library is synced with OneDrive, and
    # list operations go through the "Grade Review Bridge" Power Automate flow.
    library_local_path: str = ""      # the synced folder on this PC
    library_url: str = ""             # the library's address in the browser (for links)
    list_name: str = "Grade Review Tracker"
    bridge_timeout_seconds: int = 900


@dataclass
class WorkerConfig:
    poll_seconds: int = 300


@dataclass
class AppConfig:
    """The review web app (`grade-review serve`)."""
    # "dev": pick who you are on a login page; only allowed on 127.0.0.1 (prototype).
    # "header": a TLS proxy in front of the app verifies the CAC and passes the user's
    # email in `user_header`; the proxy must strip that header from incoming requests.
    auth: str = "dev"
    user_header: str = "X-Client-Email"
    admins: list[str] = field(default_factory=list)       # refresh courses, act on any course
    xo: list[str] = field(default_factory=list)
    dept_heads: list[str] = field(default_factory=list)
    storage_dir: str = ""     # database + roll-ups + CARs; default: <data_dir>/app

    def __post_init__(self) -> None:
        if self.auth not in ("dev", "header"):
            raise ValueError("app.auth must be 'dev' or 'header'")
        for name in ("admins", "xo", "dept_heads"):
            setattr(self, name, [e.strip().lower() for e in getattr(self, name) if e.strip()])


@dataclass
class Config:
    blackboard: BlackboardConfig
    sharepoint: SharePointConfig
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    app: AppConfig = field(default_factory=AppConfig)
    # course key -> last name / full name / email, a list of them, or "*" for all instructors
    course_directors: dict = field(default_factory=dict)
    data_dir: Path = DATA_DIR


def _build(cls, raw: dict, section: str):
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"Unknown key(s) in [{section}]: {', '.join(sorted(unknown))}")
    return cls(**raw)


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = Path(path or os.environ.get("GRADE_REVIEW_CONFIG", "config.toml"))
    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}. Copy config.example.toml to config.toml and fill it in."
        )
    with path.open("rb") as fh:
        raw = tomllib.load(fh)
    if "blackboard" not in raw:
        raise ValueError("config.toml is missing the [blackboard] section")
    return Config(
        blackboard=_build(BlackboardConfig, raw["blackboard"], "blackboard"),
        sharepoint=_build(SharePointConfig, raw.get("sharepoint", {}), "sharepoint"),
        worker=_build(WorkerConfig, raw.get("worker", {}), "worker"),
        app=_build(AppConfig, raw.get("app", {}), "app"),
        course_directors=dict(raw.get("course_directors", {})),
    )
