"""Configuration loading (config.toml) and local data paths."""

from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


def _default_data_dir() -> Path:
    """Per-user app data folder, outside the repo (credentials and student data live here).

    Windows: %LOCALAPPDATA%\\grade_review. macOS: ~/Library/Application Support/grade_review.
    Linux: $XDG_DATA_HOME/grade_review or ~/.local/share/grade_review.
    GRADE_REVIEW_DATA_DIR overrides all of these.
    """
    if os.environ.get("GRADE_REVIEW_DATA_DIR"):
        return Path(os.environ["GRADE_REVIEW_DATA_DIR"]).expanduser()
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"]) / "grade_review"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "grade_review"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "grade_review"


DATA_DIR = _default_data_dir()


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
    separate_sections: list[str] = field(default_factory=list)   # course keys kept one row per section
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
    app: AppConfig = field(default_factory=AppConfig)
    # course key -> last name / full name / email, a list of them, or "*" for all instructors
    course_directors: dict = field(default_factory=dict)
    data_dir: Path = DATA_DIR
    config_path: Path | None = None     # where this was loaded from, so the app can save to it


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
        app=_build(AppConfig, raw.get("app", {}), "app"),
        course_directors=dict(raw.get("course_directors", {})),
        config_path=path,
    )


def _norm_key(key: str) -> str:
    return re.sub(r"[\s\-_]", "", key).upper()


def _toml(value) -> str:
    if isinstance(value, str):
        return json.dumps(value)            # a JSON string is a valid TOML basic string
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{k} = {_toml(v)}" for k, v in value.items()) + " }"
    return "[" + ", ".join(_toml(v) for v in value) + "]"


def save_course_director(path: Path, key: str, value: str | list | dict) -> None:
    """Set `key = value` under [course_directors] in config.toml, keeping the rest of the
    file (comments included) as it is. Replaces an existing entry for the same course."""
    text = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    entry = f"{json.dumps(key)} = {_toml(value)}"
    header = next((i for i, ln in enumerate(lines) if re.match(r"\s*\[course_directors\]\s*(#.*)?$", ln)), None)
    if header is None:
        lines += ["", "[course_directors]", entry]
    else:
        end = next((i for i in range(header + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
        for i in range(header + 1, end):
            m = re.match(r'\s*"?([^"#=]+?)"?\s*=', lines[i])
            if m and _norm_key(m.group(1)) == _norm_key(key):
                lines[i] = entry
                break
        else:
            while end > header + 1 and not lines[end - 1].strip():
                end -= 1
            lines.insert(end, entry)
    new = nl.join(lines) + nl
    parsed = tomllib.loads(new).get("course_directors", {})
    if parsed.get(key) != value:            # never write a file that doesn't say what we meant
        raise ValueError(f"Couldn't update [course_directors] for {key} in {path}.")
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(new.encode("utf-8"))
    os.replace(tmp, path)
