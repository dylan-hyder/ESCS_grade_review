"""Blackboard login via a real browser (Selenium), reused by plain HTTP calls.

Flow:
  1. Try saved cookies.
  2. Try a headless browser with the saved profile (works if SSO "remembers" you).
  3. If allowed, open a visible browser so you can log in yourself (SSO/MFA/CAC).
Your password is never read or stored by this code; only the resulting session
cookies are saved, under your local app-data folder.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import requests

from .blackboard import BlackboardClient, SessionExpired
from .config import Config


def _paths(cfg: Config) -> tuple[Path, Path]:
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    return cfg.data_dir / "bb_session.json", cfg.data_dir / f"{cfg.blackboard.browser}-profile"


def _make_driver(browser: str, profile_dir: Path, headless: bool):
    from selenium import webdriver  # imported lazily: only needed when logging in

    if browser == "edge":
        opts = webdriver.EdgeOptions()
    else:
        opts = webdriver.ChromeOptions()
    opts.add_argument(f"--user-data-dir={profile_dir}")
    opts.add_argument("--no-first-run")
    if headless:
        opts.add_argument("--headless=new")
        opts.add_argument("--window-size=1400,1000")
    # Selenium Manager downloads the matching driver automatically.
    return webdriver.Edge(options=opts) if browser == "edge" else webdriver.Chrome(options=opts)


def _capture(driver) -> dict:
    return {
        "user_agent": driver.execute_script("return navigator.userAgent"),
        "cookies": driver.get_cookies(),
        "saved_at": time.time(),
    }


def _session_from(state: dict) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = state.get("user_agent", "grade-review")
    s.headers["Accept"] = "application/json"
    for c in state.get("cookies", []):
        s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
    return s


def _client(cfg: Config, state: dict) -> BlackboardClient:
    return BlackboardClient(cfg.blackboard.base_url, _session_from(state))


def interactive_login(cfg: Config) -> BlackboardClient:
    """Open a visible browser; you log in normally; the session is saved."""
    session_file, profile = _paths(cfg)
    driver = _make_driver(cfg.blackboard.browser, profile, headless=False)
    try:
        driver.get(cfg.blackboard.base_url)
        input("\nLog in to Blackboard in the browser window (SSO/MFA as usual).\n"
              "When you can see your Blackboard home page, press Enter here... ")
        state = _capture(driver)
    finally:
        driver.quit()
    client = _client(cfg, state)
    if not client.is_authenticated(cfg.blackboard.username):
        raise SessionExpired(
            "Login didn't produce a working session. Check blackboard.username in config.toml "
            "and that you reached the Blackboard home page before pressing Enter."
        )
    session_file.write_text(json.dumps(state), encoding="utf-8")
    return client


def _headless_login(cfg: Config) -> dict | None:
    _, profile = _paths(cfg)
    driver = _make_driver(cfg.blackboard.browser, profile, headless=True)
    try:
        driver.get(cfg.blackboard.base_url)
        time.sleep(8)  # let any SSO redirects finish
        return _capture(driver)
    except Exception:
        return None
    finally:
        driver.quit()


def get_client(cfg: Config, interactive: bool = True) -> BlackboardClient:
    session_file, _ = _paths(cfg)
    username = cfg.blackboard.username

    if session_file.exists():
        client = _client(cfg, json.loads(session_file.read_text(encoding="utf-8")))
        if client.is_authenticated(username):
            return client

    state = _headless_login(cfg)
    if state:
        client = _client(cfg, state)
        if client.is_authenticated(username):
            session_file.write_text(json.dumps(state), encoding="utf-8")
            return client

    if interactive:
        return interactive_login(cfg)
    raise SessionExpired("Blackboard session expired; run `grade-review login`.")
