"""Windows and macOS: data folder location and file paths saved in the database."""

from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from grade_review import config
from grade_review.webapp.service import _rel, stored_path


@pytest.mark.parametrize("platform,env,expected", [
    ("win32", {"LOCALAPPDATA": r"C:\Users\me\AppData\Local"}, Path(r"C:\Users\me\AppData\Local") / "grade_review"),
    ("darwin", {}, Path.home() / "Library" / "Application Support" / "grade_review"),
    ("linux", {}, Path.home() / ".local" / "share" / "grade_review"),
    ("darwin", {"GRADE_REVIEW_DATA_DIR": "/srv/gr"}, Path("/srv/gr")),
])
def test_data_dir_per_platform(monkeypatch, platform, env, expected):
    for var in ("LOCALAPPDATA", "GRADE_REVIEW_DATA_DIR", "XDG_DATA_HOME"):
        monkeypatch.delenv(var, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(config.sys, "platform", platform)
    assert config._default_data_dir() == expected


def test_saved_paths_use_forward_slashes_on_every_os():
    assert _rel(PureWindowsPath("2026 Fall") / "CS110" / "v1" / "x.pdf") == "2026 Fall/CS110/v1/x.pdf"
    assert _rel(PurePosixPath("2026 Fall") / "CS110" / "x.pdf") == "2026 Fall/CS110/x.pdf"


def test_paths_saved_on_windows_open_anywhere(tmp_path):
    f = tmp_path / "2026 Fall" / "CS110" / "v1" / "x.pdf"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"%PDF")
    assert stored_path(tmp_path, r"2026 Fall\CS110\v1\x.pdf") == f       # older rows written on Windows
    assert stored_path(tmp_path, "2026 Fall/CS110/v1/x.pdf") == f        # rows written now
    assert stored_path(tmp_path, r"2026 Fall\CS110\v1\x.pdf").read_bytes() == b"%PDF"
