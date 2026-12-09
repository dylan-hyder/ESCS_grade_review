"""Browser sign-in: tolerate SSO redirects, stop only when the window is really closed."""

import pytest

from grade_review import bb_auth
from grade_review.blackboard import SessionExpired
from grade_review.config import BlackboardConfig, Config


class FakeDriver:
    def __init__(self, script):
        self.script = list(script)       # per poll: "redirect" (page not scriptable), "closed", or "ok"
        self.window_handles = ["w1"]
        self.current_window_handle = "w1"
        self.quit_called = False

    def get(self, url):
        pass

    def execute_script(self, js):
        step = self.script.pop(0) if self.script else "ok"
        if step == "closed":
            self.window_handles = []
            raise RuntimeError("no such window")
        if step == "redirect":
            raise RuntimeError("javascript error: page is navigating")
        return "UA"

    def get_cookies(self):
        return [{"name": "s", "value": "1", "domain": "bb", "path": "/"}]

    def quit(self):
        self.quit_called = True


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(BlackboardConfig(base_url="https://bb", username="me"))
    monkeypatch.setattr(type(c), "data_dir", property(lambda self: tmp_path))
    monkeypatch.setattr(bb_auth.BlackboardClient, "is_authenticated", lambda self, u: True)
    return c


def test_sign_in_survives_redirects(cfg, monkeypatch):
    driver = FakeDriver(["redirect", "redirect", "ok"])
    monkeypatch.setattr(bb_auth, "_make_driver", lambda *a, **k: driver)
    bb_auth.browser_login(cfg, poll=0)
    assert (cfg.data_dir / "bb_session.json").exists() and driver.quit_called


def test_closed_window_stops_sign_in(cfg, monkeypatch):
    monkeypatch.setattr(bb_auth, "_make_driver", lambda *a, **k: FakeDriver(["closed"]))
    with pytest.raises(SessionExpired, match="closed"):
        bb_auth.browser_login(cfg, poll=0)
    assert not bb_auth._browser_lock.locked()
