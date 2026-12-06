"""Browsers installed as snaps, which have their own /tmp (fake browsers)."""
from html2image import Html2Image
from html2image.browsers import chrome_cdp, firefox, firefox_bidi
from html2image.browsers import search_utils

import os
import platform
import shutil

import pytest


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Gives a home folder of its own to a Linux machine."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    return home


def which(monkeypatch, path):
    monkeypatch.setattr(shutil, "which", lambda executable: str(path))


@pytest.mark.parametrize("path, snap", [
    ("/snap/bin/chromium", "chromium"),
    ("/snap/bin/firefox", "firefox"),
    # A command of the snap other than the one named after it.
    ("/snap/bin/chromium.chromedriver", "chromium"),
])
def test_snap_folder(monkeypatch, home, path, snap):
    which(monkeypatch, path)

    folder = search_utils.snap_folder("browser")

    assert folder == str(home / "snap" / snap / "common")
    assert os.path.isdir(folder)


def test_snap_folder_of_a_script_that_starts_the_snap(
    monkeypatch, home, tmp_path,
):
    # On Ubuntu, /usr/bin/firefox can be such a script.
    script = tmp_path / "firefox"
    script.write_text('#!/bin/sh\nexec /snap/bin/firefox "$@"\n')
    which(monkeypatch, script)

    assert search_utils.snap_folder("firefox") == str(
        home / "snap" / "firefox" / "common"
    )


@pytest.mark.parametrize("content", [
    b"\x7fELF\x02\x01\x01/snap/bin/chromium",
    b'#!/bin/sh\nexec /usr/lib/chromium/chromium "$@"\n',
], ids=["program", "other script"])
def test_snap_folder_of_another_browser(monkeypatch, home, tmp_path, content):
    executable = tmp_path / "chromium"
    executable.write_bytes(content)
    which(monkeypatch, executable)

    assert search_utils.snap_folder("chromium") is None
    assert not (home / "snap").exists()


def test_snap_folder_on_windows(monkeypatch, home):
    which(monkeypatch, "/snap/bin/chromium")
    monkeypatch.setattr(platform, "system", lambda: "Windows")

    assert search_utils.snap_folder("chromium") is None


def test_chrome_profile_in_the_snap_folder(monkeypatch, home):
    which(monkeypatch, "/snap/bin/chromium")
    monkeypatch.setattr(
        chrome_cdp, "find_chrome", lambda executable: "chromium"
    )
    commands = []
    monkeypatch.setattr(
        chrome_cdp.subprocess, "Popen",
        lambda command, **kwargs: commands.append(command),
    )
    browser = chrome_cdp.ChromeCDP()

    browser._start_chrome()

    profile = os.path.dirname(browser._user_data_dir)
    assert profile == str(home / "snap" / "chromium" / "common")
    assert f"--user-data-dir={browser._user_data_dir}" in commands[0]


@pytest.mark.parametrize("module, name", [
    (firefox_bidi, "FirefoxBiDi"),
    (firefox, "FirefoxHeadlessScreenshot"),
])
def test_firefox_profile_in_the_snap_folder(monkeypatch, home, module, name):
    which(monkeypatch, "/snap/bin/firefox")
    monkeypatch.setattr(module, "find_firefox", lambda executable: "firefox")
    profiles = []

    def popen(command, **kwargs):
        profiles.append(command[command.index("--profile") + 1])
        raise OSError("not started")

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    browser = getattr(module, name)()

    with pytest.raises(OSError, match="not started"):
        if module is firefox:
            browser.screenshot("about:blank", str(home))
        else:
            browser._start_firefox()

    assert os.path.dirname(profiles[0]) == str(
        home / "snap" / "firefox" / "common"
    )


def test_pages_in_the_snap_folder(monkeypatch, home, tmp_path):
    which(monkeypatch, "/snap/bin/chromium")
    monkeypatch.setattr(
        chrome_cdp, "find_chrome", lambda executable: "chromium"
    )

    default = Html2Image(output_path=str(tmp_path))
    given = Html2Image(output_path=str(tmp_path), temp_path=str(tmp_path))

    assert default.temp_path == str(
        home / "snap" / "chromium" / "common" / "html2image"
    )
    assert given.temp_path == str(tmp_path)
