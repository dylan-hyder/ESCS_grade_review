"""Blackboard login via a real browser (Selenium), reused by plain HTTP calls.

Flow:
  1. Try saved cookies.
  2. Try a headless browser with the saved profile (works if SSO "remembers" you).
  3. If allowed, open a visible browser so you can log in yourself (SSO/MFA/CAC); the
     session is picked up automatically once Blackboard accepts it.
The web app only ever uses step 1 (`saved_client`), so it never launches a browser behind
your back; admins sign in again from the app's banner.
Your password is never read or stored by this code; only the resulting session
cookies are saved, under your local app-data folder.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable

import requests

from .blackboard import BlackboardClient, BlackboardError, SessionExpired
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


def _follow_open_window(driver) -> bool:
    """After a failed read: switch to a still-open window and return True, or False if all are closed."""
    try:
        handles = driver.window_handles
    except Exception:
        return False  # browser process is gone
    if not handles:
        return False
    try:
        if driver.current_window_handle in handles:
            return True
    except Exception:
        pass
    try:
        driver.switch_to.window(handles[-1])
    except Exception:
        pass
    return True


def _session_from(state: dict) -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = state.get("user_agent", "grade-review")
    s.headers["Accept"] = "application/json"
    for c in state.get("cookies", []):
        s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
    return s


def _client(cfg: Config, state: dict) -> BlackboardClient:
    return BlackboardClient(cfg.blackboard.base_url, _session_from(state))


# A browser profile can only be open in one Chrome/Edge at a time; a second launch crashes.
_browser_lock = threading.Lock()


class LoginInProgress(BlackboardError):
    """Another Blackboard login window is already open."""


def saved_client(cfg: Config) -> BlackboardClient:
    """The saved session only: never opens a browser. Raises SessionExpired if it no longer works."""
    session_file, _ = _paths(cfg)
    if session_file.exists():
        try:
            state = json.loads(session_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None
        if state:
            client = _client(cfg, state)
            if client.is_authenticated(cfg.blackboard.username):
                return client
    raise SessionExpired("Blackboard session expired; sign in to Blackboard again.")


def browser_login(cfg: Config, timeout: float = 600, poll: float = 3,
                  on_waiting: Callable[[], None] | None = None) -> BlackboardClient:
    """Open a visible browser and wait until you're signed in; the session is saved automatically.

    No need to press anything: the window closes itself once Blackboard accepts the session.
    """
    if not _browser_lock.acquire(blocking=False):
        raise LoginInProgress("A Blackboard sign-in window is already open.")
    session_file, profile = _paths(cfg)
    try:
        driver = _make_driver(cfg.blackboard.browser, profile, headless=False)
        try:
            driver.get(cfg.blackboard.base_url)
            if on_waiting:
                on_waiting()
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                time.sleep(poll)
                try:
                    state = _capture(driver)
                except Exception as e:
                    # Mid-redirect (SSO/CAC pages) the page can't be scripted for a moment, or the
                    # login moved to another tab. Only give up when no browser window is left.
                    if not _follow_open_window(driver):
                        raise SessionExpired("The sign-in window was closed before login finished.") from e
                    continue
                client = _client(cfg, state)
                try:
                    ok = client.is_authenticated(cfg.blackboard.username)
                except requests.RequestException:
                    ok = False  # network blip mid-SSO: keep waiting
                if ok:
                    session_file.write_text(json.dumps(state), encoding="utf-8")
                    return client
            raise SessionExpired(f"Sign-in wasn't finished within {int(timeout // 60)} minutes.")
        finally:
            try:
                driver.quit()
            except Exception:
                pass
    finally:
        _browser_lock.release()


def interactive_login(cfg: Config) -> BlackboardClient:
    """Command-line login: open a browser, wait for you to sign in, save the session."""
    return browser_login(cfg, on_waiting=lambda: print(
        "\nSign in to Blackboard in the browser window (SSO/MFA/CAC as usual).\n"
        "The window closes by itself once you're in.", flush=True))


def _headless_login(cfg: Config) -> dict | None:
    if not _browser_lock.acquire(blocking=False):
        return None
    _, profile = _paths(cfg)
    try:
        driver = _make_driver(cfg.blackboard.browser, profile, headless=True)
    except Exception:
        _browser_lock.release()
        return None
    try:
        driver.get(cfg.blackboard.base_url)
        time.sleep(8)  # let any SSO redirects finish
        return _capture(driver)
    except Exception:
        return None
    finally:
        try:
            driver.quit()
        except Exception:
            pass
        _browser_lock.release()


def get_client(cfg: Config, interactive: bool = True) -> BlackboardClient:
    """Saved session, then a hidden browser (if SSO remembers you), then (if allowed) a visible one."""
    session_file, _ = _paths(cfg)
    try:
        return saved_client(cfg)
    except SessionExpired:
        pass

    state = _headless_login(cfg)
    if state:
        client = _client(cfg, state)
        if client.is_authenticated(cfg.blackboard.username):
            session_file.write_text(json.dumps(state), encoding="utf-8")
            return client

    if interactive:
        return interactive_login(cfg)
    raise SessionExpired("Blackboard session expired; run `grade-review login`.")
