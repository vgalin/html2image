"""Tests of what the browsers do when a screenshot fails.

Most tests use fake connections. The tests that start a browser skip if it
is not found on the current machine, and only open local pages.
"""

from html2image import (
    Html2Image,
    BrowserError,
    BrowserTimeoutError,
    CaptureTooLargeError,
    FullPageWarning,
    PageLoadError,
    PageLoadTimeoutError,
)
from html2image.browsers import chrome, chrome_cdp, edge, firefox, firefox_bidi
from html2image.browsers.browser import (
    PAGE_LOAD_TIMEOUT,
    PAGE_LOAD_TIMEOUT_HINT,
    START_TIMEOUT,
    START_TIMEOUT_HINT,
    needs_restart,
    remove_profile,
)
from PIL import Image
from websocket import (
    WebSocketConnectionClosedException,
    WebSocketTimeoutException,
)

import base64
import json
import logging
import math
import os
import platform
import pytest
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time

BROWSERS = ["chrome", "edge", "firefox"]

LOST_CONNECTION_ERRORS = [
    ConnectionResetError(10054, "An existing connection was forcibly closed"),
    BrokenPipeError(32, "Broken pipe"),
    ConnectionAbortedError(10053, "An established connection was aborted"),
    WebSocketConnectionClosedException("Connection to remote host was lost."),
]


class FakeWebSocket:
    """Replays messages, then times out like an idle connection.

    The messages given as text are replayed as they are. `send_error` and
    `recv_error` are raised instead, if given.
    """

    def __init__(self, messages=(), send_error=None, recv_error=None):
        self.messages = [
            message if isinstance(message, str) else json.dumps(message)
            for message in messages
        ]
        self.send_error = send_error
        self.recv_error = recv_error

    def send(self, payload):
        if self.send_error:
            raise self.send_error

    def settimeout(self, timeout):
        pass

    def recv(self):
        if self.recv_error:
            raise self.recv_error
        if not self.messages:
            raise WebSocketTimeoutException()
        return self.messages.pop(0)


class FakeChrome(FakeWebSocket):
    """Answers each CDP command, as Chrome would for a page that loads.

    `navigations` are the answers to the Page.navigate commands, in order.
    """

    def __init__(self, navigations=()):
        super().__init__()
        self.navigations = list(navigations)
        self.methods = []
        self.commands = []

    def send(self, payload):
        command = json.loads(payload)
        self.methods.append(command["method"])
        self.commands.append(command)
        answer = {"id": command["id"], "result": {}}
        if command["method"] == "Page.navigate":
            answer = {"id": command["id"], **self.navigations.pop(0)}
        elif command["method"] == "Page.captureScreenshot":
            answer["result"]["data"] = base64.b64encode(b"image").decode()
        self.messages.append(json.dumps(answer))

        loader_id = answer.get("result", {}).get("loaderId")
        if loader_id:
            self.messages.append(json.dumps({
                "method": "Page.lifecycleEvent",
                "params": {"frameId": "main", "loaderId": loader_id, "name": "load"},
            }))


LOADED = {"result": {"frameId": "main", "loaderId": "page"}}


def _failed(error_text):
    return {"result": {"frameId": "main", "loaderId": "page", "errorText": error_text}}


@pytest.fixture
def cdp_browser(monkeypatch):
    monkeypatch.setattr(chrome_cdp, "find_chrome", lambda executable: "chrome")
    return chrome_cdp.ChromeCDP()


@pytest.fixture
def bidi_browser(monkeypatch):
    monkeypatch.setattr(
        firefox_bidi, "find_firefox", lambda executable: "firefox"
    )
    browser = firefox_bidi.FirefoxBiDi()
    browser._context_id = "context"
    return browser


@pytest.fixture
def restarts(monkeypatch, cdp_browser, bidi_browser):
    """Counts the restarts of the fake browsers, which are both started.

    Their private pages are opened and closed without any message.
    """
    count = []
    for browser in (cdp_browser, bidi_browser):
        browser._ws = FakeWebSocket()
        monkeypatch.setattr(browser, "__exit__", lambda *exc: count.append("exit"))
        monkeypatch.setattr(browser, "__enter__", lambda: count.append("enter"))
        monkeypatch.setattr(
            browser, "_open_private_page", lambda **options: True
        )
        monkeypatch.setattr(browser, "_close_page", lambda: None)
    return count


# Part A: the browser is only restarted when it may be unusable.

@pytest.mark.parametrize("error, restart", [
    (PageLoadError("Navigation failed: net::ERR_NAME_NOT_RESOLVED"), False),
    (PageLoadTimeoutError("Timed out"), True),
    (ValueError('"div[" is not a valid CSS selector.'), False),
    (CaptureTooLargeError("Too large"), False),
    (ImportError("pyvips is required"), False),
    (FullPageWarning("A seam could not be checked."), False),
    (BrowserError("CDP error -32000: Not allowed"), True),
    (BrowserTimeoutError("Timed out"), True),
    (BrowserError("The connection to the browser was lost."), True),
    (OSError(22, "Invalid argument"), True),
    (KeyError("result"), True),
])
def test_needs_restart(error, restart):
    assert needs_restart(error) is restart


@pytest.mark.parametrize("browser_name", ["cdp", "bidi"])
@pytest.mark.parametrize("error, restart", [
    (PageLoadError("Navigation failed"), False),
    (ValueError("Invalid selector"), False),
    (PageLoadTimeoutError("Timed out"), True),
    (BrowserError("Lost"), True),
])
def test_screenshot_restarts_only_if_needed(
    monkeypatch, restarts, cdp_browser, bidi_browser, tmp_path,
    browser_name, error, restart,
):
    browser = cdp_browser if browser_name == "cdp" else bidi_browser

    def fail(*args, **kwargs):
        raise error

    first_command = "cdp_send" if browser_name == "cdp" else "_set_viewport"
    monkeypatch.setattr(browser, first_command, fail)

    with pytest.raises(type(error)):
        browser.screenshot("http://127.0.0.1:1/", str(tmp_path))

    assert restarts == (["exit", "enter"] if restart else [])


@pytest.mark.parametrize("browser_name", ["cdp", "bidi"])
def test_malformed_url_does_not_reach_the_browser(
    restarts, cdp_browser, bidi_browser, tmp_path, browser_name,
):
    browser = cdp_browser if browser_name == "cdp" else bidi_browser
    browser._ws = FakeWebSocket(send_error=AssertionError("sent"))

    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        browser.screenshot("http://[malformed", str(tmp_path))

    assert restarts == []


def test_cdp_error_answer_to_navigation_is_page_load_error(
    restarts, cdp_browser, tmp_path,
):
    cdp_browser._ws = FakeChrome(navigations=[
        {"error": {"code": -32000, "message": "Cannot navigate to invalid URL"}},
    ])

    with pytest.raises(PageLoadError) as excinfo:
        cdp_browser.screenshot("example.com", str(tmp_path))

    assert str(excinfo.value) == "Navigation failed: Cannot navigate to invalid URL"
    assert restarts == []


def test_cdp_error_answer_to_another_command_is_browser_error(cdp_browser):
    cdp_browser._ws = FakeWebSocket([
        {"id": 2, "error": {"code": -32000, "message": "Not allowed"}},
    ])

    with pytest.raises(BrowserError, match="Not allowed"):
        cdp_browser._wait_for_navigation_complete(1, timeout=1)


def test_cdp_navigation_timeout_message(cdp_browser):
    cdp_browser._ws = FakeWebSocket()

    with pytest.raises(PageLoadTimeoutError) as excinfo:
        cdp_browser._wait_for_navigation_complete(1, timeout=0.2)

    assert str(excinfo.value) == (
        "The page did not finish loading within 0.2 seconds. "
        + PAGE_LOAD_TIMEOUT_HINT
    )


DIALOG = {
    "method": "Page.javascriptDialogOpening",
    "sessionId": "page",
    "params": {"type": "confirm", "message": "Continue?"},
}


def test_cdp_dialog_is_closed(cdp_browser):
    cdp_browser._session_id = "page"
    ws = cdp_browser._ws = FakeWebSocket([
        DIALOG,
        # The dialog was already closed, for example by a navigation.
        {"id": 0, "sessionId": "page", "error": {
            "code": -32602, "message": "No dialog is showing",
        }},
        {"id": 1, "sessionId": "page", "result": {"done": True}},
    ])
    sent = []
    ws.send = lambda payload: sent.append(json.loads(payload))

    assert cdp_browser._wait_for_result(1, timeout=1)["result"] == {
        "done": True,
    }
    assert sent == [{
        "id": 0,
        "method": "Page.handleJavaScriptDialog",
        "params": {"accept": False},
        "sessionId": "page",
    }]


def test_cdp_dialogs_without_end_time_out(cdp_browser):
    cdp_browser._session_id = "page"
    ws = cdp_browser._ws = FakeWebSocket()
    # The page opens its dialog again as soon as it is closed, for 2
    # seconds.
    end = time.monotonic() + 2

    def recv():
        if time.monotonic() > end:
            raise WebSocketTimeoutException()
        time.sleep(0.01)
        return json.dumps(DIALOG)

    ws.recv = recv

    with pytest.raises(BrowserTimeoutError):
        cdp_browser._wait_for_result(1, timeout=0.2)
    assert time.monotonic() < end


# Part B: a lost connection to the browser is a BrowserError.

@pytest.mark.parametrize("error", LOST_CONNECTION_ERRORS)
def test_cdp_lost_connection_while_receiving(cdp_browser, error):
    cdp_browser._ws = FakeWebSocket(recv_error=error)

    for wait in (
        lambda: cdp_browser._wait_for_result(1, timeout=1),
        lambda: cdp_browser._wait_for_navigation_complete(1, timeout=1),
    ):
        with pytest.raises(BrowserError) as excinfo:
            wait()

        assert type(excinfo.value) is BrowserError
        assert excinfo.value.__cause__ is error


@pytest.mark.parametrize("error", LOST_CONNECTION_ERRORS)
def test_cdp_lost_connection_while_sending(cdp_browser, error):
    cdp_browser._ws = FakeWebSocket(send_error=error)

    with pytest.raises(BrowserError) as excinfo:
        cdp_browser.cdp_send("Page.enable")

    assert excinfo.value.__cause__ is error


@pytest.mark.parametrize("error", LOST_CONNECTION_ERRORS)
def test_bidi_lost_connection(bidi_browser, error):
    for fake in (
        FakeWebSocket(recv_error=error),
        FakeWebSocket(send_error=error),
    ):
        bidi_browser._ws = fake
        for command in (bidi_browser._get_tree, lambda: bidi_browser._navigate("about:blank")):
            with pytest.raises(BrowserError) as excinfo:
                command()

            # Not a PageLoadError, which would keep the lost browser.
            assert type(excinfo.value) is BrowserError
            assert excinfo.value.__cause__ is error


# An empty message is what the WebSocket connection returns once the browser
# closed it.
UNREADABLE_MESSAGES = [
    ("", "The connection to the browser was lost."),
    ("not JSON", "Could not read a message from the browser."),
]


@pytest.mark.parametrize("raw, error", UNREADABLE_MESSAGES)
def test_cdp_unreadable_message_is_browser_error(cdp_browser, raw, error):
    cdp_browser._ws = FakeWebSocket([raw])

    with pytest.raises(BrowserError) as excinfo:
        cdp_browser._wait_for_result(1, timeout=1)

    assert type(excinfo.value) is BrowserError
    assert str(excinfo.value) == error


@pytest.mark.parametrize("raw, error", UNREADABLE_MESSAGES)
def test_bidi_unreadable_message_is_browser_error(bidi_browser, raw, error):
    for command in (bidi_browser._get_tree, lambda: bidi_browser._navigate("about:blank")):
        bidi_browser._ws = FakeWebSocket([raw])

        with pytest.raises(BrowserError) as excinfo:
            command()

        assert type(excinfo.value) is BrowserError
        assert str(excinfo.value) == error


@pytest.mark.parametrize("browser_name", ["cdp", "bidi"])
def test_screenshot_restarts_after_closed_connection(
    restarts, cdp_browser, bidi_browser, tmp_path, browser_name,
):
    browser = cdp_browser if browser_name == "cdp" else bidi_browser
    browser._ws = FakeWebSocket([""])

    with pytest.raises(BrowserError, match="connection to the browser was lost"):
        browser.screenshot("http://127.0.0.1:1/", str(tmp_path))

    assert restarts == ["exit", "enter"]


def test_cdp_browser_pid_unknown(cdp_browser):
    cdp_browser._ws = FakeWebSocket([
        {"id": 1, "result": {"processInfo": [{"type": "renderer", "id": 5}]}},
    ])

    assert cdp_browser._find_browser_pid() is None


def test_cdp_file_error_is_not_wrapped(cdp_browser, tmp_path):
    cdp_browser._ws = FakeChrome()

    with pytest.raises(FileNotFoundError):
        cdp_browser._capture(
            str(tmp_path / "missing_folder" / "page.png"),
            {"x": 0, "y": 0, "width": 10, "height": 10},
        )


TRANSPARENT = {"r": 0, "g": 0, "b": 0, "a": 0}
WHITE = {"r": 255, "g": 255, "b": 255, "a": 1}
HALF_RED = {"r": 255, "g": 0, "b": 0, "a": 128 / 255}


@pytest.mark.parametrize("flags, image, color", [
    ([], "page.png", TRANSPARENT),
    ([], "page.jpg", None),
    (["--default-background-color=FF000080"], "page.png", HALF_RED),
    (["--default-background-color=FFFFFF"], "page.png", WHITE),
    # A JPEG image has no transparency: the color is put on white, as
    # the tiles of a full page are.
    (
        ["--default-background-color=ff000080"], "page.jpg",
        {"r": 255, "g": 127, "b": 127, "a": 1},
    ),
    (["--default-background-color=00000000"], "page.jpg", WHITE),
])
def test_cdp_capture_background_color(
    cdp_browser, tmp_path, flags, image, color
):
    cdp_browser.flags = flags
    cdp_browser._ws = FakeChrome()

    cdp_browser._capture(
        str(tmp_path / image), {"x": 0, "y": 0, "width": 10, "height": 10}
    )

    override = "Emulation.setDefaultBackgroundColorOverride"
    capture = "Page.captureScreenshot"
    assert cdp_browser._ws.commands[0]["params"].get("color") == color
    if color:
        # The color is removed after the capture.
        assert cdp_browser._ws.methods == [override, capture, override]
        assert cdp_browser._ws.commands[2]["params"] == {}
    else:
        # The override of an earlier capture is removed before it.
        assert cdp_browser._ws.methods == [override, capture]


def test_cdp_browser_is_killed_after_a_failed_connection(
    monkeypatch, cdp_browser
):
    # On Windows, Edge hands over to another process and exits, so only
    # its process ID, which Chrome gave, can stop the browser.
    monkeypatch.setattr(
        chrome_cdp, "os", type("FakeOs", (), {"name": "nt", "path": os.path})
    )
    commands = []
    monkeypatch.setattr(
        chrome_cdp.subprocess, "run",
        lambda command, **kwargs: commands.append(command),
    )
    cdp_browser.proc = FakeFirefoxProcess(returncode=0)
    cdp_browser._browser_pid = 1234
    # The connection failed: `_connect_ws()` closed the WebSocket.
    cdp_browser._ws = None

    cdp_browser.__exit__()

    assert commands == [["taskkill", "/PID", "1234", "/T", "/F"]]


# Part C: with Firefox, a URL that starts a download is a PageLoadError.

def _download_will_begin(context="context", navigation="requested"):
    return {
        "type": "event",
        "method": "browsingContext.downloadWillBegin",
        "params": {"context": context, "navigation": navigation},
    }


NAVIGATED = {"type": "success", "id": 1, "result": {
    "navigation": "requested", "url": "file:///previous.html",
}}
STATUS = {"type": "success", "id": 2, "result": {"ready": False}}


@pytest.mark.parametrize("messages", [
    [_download_will_begin(), NAVIGATED, STATUS],
    # Firefox can report the download after its answer, with another
    # navigation ID.
    [NAVIGATED, _download_will_begin(navigation="other"), STATUS],
])
def test_bidi_download_is_page_load_error(bidi_browser, messages):
    bidi_browser._downloads_reported = True
    bidi_browser._ws = FakeWebSocket(messages)

    with pytest.raises(PageLoadError, match="started a download"):
        bidi_browser._navigate("http://127.0.0.1:1/file")


def test_bidi_download_in_another_context_is_ignored(bidi_browser):
    bidi_browser._downloads_reported = True
    bidi_browser._ws = FakeWebSocket([
        _download_will_begin(context="frame"), NAVIGATED, STATUS,
    ])

    bidi_browser._navigate("http://127.0.0.1:1/")


# The answer of Firefox when a URL starts a download in a new tab.
LEFT_BLANK = {"type": "success", "id": 1, "result": {
    "navigation": "requested", "url": "about:blank",
}}


@pytest.mark.parametrize("downloads_reported, messages", [
    # Firefox reports the download after its answer to session.status.
    (True, [LEFT_BLANK, STATUS, _download_will_begin()]),
    # Firefox 143 and older do not report downloads.
    (False, [LEFT_BLANK]),
], ids=["late event", "no event"])
def test_bidi_new_tab_left_blank_is_page_load_error(
    bidi_browser, downloads_reported, messages,
):
    bidi_browser._downloads_reported = downloads_reported
    bidi_browser._ws = FakeWebSocket(messages)

    with pytest.raises(PageLoadError, match="did not load a page"):
        bidi_browser._navigate("http://127.0.0.1:1/file")


def test_bidi_blank_page_can_be_loaded(bidi_browser):
    bidi_browser._downloads_reported = True
    bidi_browser._ws = FakeWebSocket([LEFT_BLANK, STATUS])

    bidi_browser._navigate("about:blank")


class FakeFirefoxProcess:
    """A Firefox process that does not exit by itself, or that exited with
    `returncode`."""

    def __init__(self, returncode=None):
        self.waits = []
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waits.append(timeout)
        raise subprocess.TimeoutExpired("firefox", timeout)


@pytest.mark.parametrize("fake, waits", [
    # Firefox 116 and older do not know browser.close.
    (FakeWebSocket([{
        "type": "error", "id": 1, "error": "unknown command",
        "message": "browser.close",
    }]), []),
    # Firefox was lost.
    (FakeWebSocket([""]), []),
    (FakeWebSocket(recv_error=LOST_CONNECTION_ERRORS[0]), []),
    (FakeWebSocket(send_error=LOST_CONNECTION_ERRORS[1]), []),
    # Firefox accepted, but did not exit in time.
    (FakeWebSocket([{"type": "success", "id": 1, "result": {}}]), [5]),
], ids=["refused", "closed", "reset", "broken pipe", "accepted"])
def test_firefox_is_stopped_if_it_does_not_close(
    monkeypatch, bidi_browser, fake, waits,
):
    process = FakeFirefoxProcess()
    bidi_browser._ws = fake
    bidi_browser.proc = process
    stopped = []
    monkeypatch.setattr(
        bidi_browser, "_shutdown_process_tree", lambda: stopped.append(True)
    )

    bidi_browser.__exit__()

    assert stopped == [True]
    assert process.waits == waits
    assert bidi_browser._ws is None
    assert bidi_browser.proc is None


@pytest.mark.parametrize("fixture, attribute", [
    ("cdp_browser", "_user_data_dir"),
    ("bidi_browser", "_profile_dir"),
])
@pytest.mark.parametrize("error", [
    PermissionError(13, "The file is used by a process"),
    # The browser deleted one of its files while it was exiting.
    FileNotFoundError(2, "The file was deleted"),
], ids=["open file", "deleted file"])
def test_profile_is_removed_once_its_files_are_closed(
    monkeypatch, request, tmp_path, fixture, attribute, error,
):
    browser = request.getfixturevalue(fixture)
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir()
    (profile_dir / "cache").write_text("cache")
    setattr(browser, attribute, str(profile_dir))
    # On Windows, the processes of a closed browser can keep files of the
    # profile open for a moment, while they exit.
    rmtree = shutil.rmtree
    attempts = []

    def locked_rmtree(path, ignore_errors=False):
        attempts.append(path)
        if len(attempts) < 3:
            if not ignore_errors:
                raise error
            return
        rmtree(path)

    monkeypatch.setattr(shutil, "rmtree", locked_rmtree)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    browser.__exit__()

    assert not profile_dir.exists()
    assert getattr(browser, attribute) is None


def test_profile_files_that_stay_open_are_left(monkeypatch, tmp_path):
    attempts = []

    def locked_rmtree(path, ignore_errors=False):
        attempts.append(ignore_errors)
        if not ignore_errors:
            raise PermissionError(13, "The file is used by a process")

    monkeypatch.setattr(shutil, "rmtree", locked_rmtree)

    remove_profile(str(tmp_path), timeout=0.3)

    # A last pass still deletes the files that are not open.
    assert attempts[0] is False
    assert attempts[-1] is True


def test_chrome_that_fails_to_launch_is_launched_again(
    monkeypatch, tmp_path, cdp_browser,
):
    # Its profile is created first, in the temporary directory.
    monkeypatch.setattr(chrome_cdp.tempfile, "tempdir", str(tmp_path))
    # On Windows, the first call to platform.system() can run "ver", and
    # html2image calls it when Chrome starts, to look for a snap.
    platform.system()
    launches = []

    def popen(command, **kwargs):
        launches.append(command)
        raise OSError("cannot start")

    monkeypatch.setattr(chrome_cdp.subprocess, "Popen", popen)
    monkeypatch.setattr(time, "sleep", lambda seconds: None)

    for _ in range(2):
        with pytest.raises(OSError, match="cannot start"):
            cdp_browser.__enter__()

        assert cdp_browser._user_data_dir is None
        assert list(tmp_path.iterdir()) == []
    assert len(launches) == 2


def test_firefox_downloads_go_in_the_profile(tmp_path, bidi_browser):
    bidi_browser._write_profile_prefs(str(tmp_path))

    prefs = (tmp_path / "user.js").read_text(encoding="utf-8")
    download_dir = json.dumps(str(tmp_path / "downloads"))
    assert 'user_pref("browser.download.folderList", 2);' in prefs
    assert f'user_pref("browser.download.dir", {download_dir});' in prefs


def test_firefox_is_not_started_again_by_windows(tmp_path, bidi_browser):
    bidi_browser._write_profile_prefs(str(tmp_path))

    prefs = (tmp_path / "user.js").read_text(encoding="utf-8")
    assert 'user_pref("toolkit.winRegisterApplicationRestart", false);' in prefs


def test_firefox_headless_is_not_started_again_by_windows(
    monkeypatch, tmp_path,
):
    monkeypatch.setattr(firefox, "find_firefox", lambda executable: "firefox")
    prefs = []

    def fake_run(command, **kwargs):
        profile_dir = command[command.index("--profile") + 1]
        with open(os.path.join(profile_dir, "user.js"), encoding="utf-8") as f:
            prefs.append(f.read())
        _save_screenshot(command)

    monkeypatch.setattr(firefox.subprocess, "run", fake_run)
    firefox.FirefoxHeadlessScreenshot().screenshot("about:blank", str(tmp_path))

    assert 'user_pref("toolkit.winRegisterApplicationRestart", false);' in prefs[0]


# Part D: net::ERR_CERT_VERIFIER_CHANGED, with which Chrome asks to retry.

@pytest.mark.parametrize("navigations, error", [
    ([_failed("net::ERR_CERT_VERIFIER_CHANGED"), LOADED], None),
    (
        [_failed("net::ERR_CERT_VERIFIER_CHANGED")] * 2,
        "Navigation failed: net::ERR_CERT_VERIFIER_CHANGED",
    ),
    (
        [_failed("net::ERR_NAME_NOT_RESOLVED")],
        "Navigation failed: net::ERR_NAME_NOT_RESOLVED",
    ),
])
def test_cdp_retries_once_after_cert_verifier_changed(
    restarts, cdp_browser, tmp_path, navigations, error,
):
    fake_chrome = FakeChrome(navigations)
    cdp_browser._ws = fake_chrome

    if error:
        with pytest.raises(PageLoadError) as excinfo:
            cdp_browser.screenshot("https://example.com/", str(tmp_path))
        assert str(excinfo.value) == error
    else:
        cdp_browser.screenshot("https://example.com/", str(tmp_path))
        assert (tmp_path / "screenshot.png").read_bytes() == b"image"

    assert fake_chrome.methods.count("Page.navigate") == len(navigations)
    assert restarts == []


# Part E: html2image connects to Firefox while it starts, then asks it once
# for a session.

class FakeFirefox(FakeWebSocket):
    """Answers each BiDi command as a started Firefox would.

    The commands in `errors` are answered with that error. Those in
    `unanswered` are not answered, as if Firefox were too slow. `waits`
    holds each command waited for, with the number of seconds.
    """

    RESULTS = {
        "session.new": {"sessionId": "session"},
        "browsingContext.getTree": {"contexts": [{"context": "tab"}]},
    }

    def __init__(self, errors=None, unanswered=()):
        super().__init__()
        self.errors = errors or {}
        self.unanswered = unanswered
        self.methods = []
        self.waits = []

    def settimeout(self, timeout):
        if timeout is not None:
            self.waits.append((self.methods[-1], round(timeout)))

    def send(self, payload):
        command = json.loads(payload)
        method = command["method"]
        self.methods.append(method)
        if method in self.unanswered:
            return
        if method in self.errors:
            answer = {"type": "error", "error": self.errors[method]}
        else:
            result = self.RESULTS.get(method, {})
            answer = {"type": "success", "result": result}
        self.messages.append(json.dumps({"id": command["id"], **answer}))


def _fake_start(monkeypatch, browser, outcomes, returncode=None):
    """Makes `browser` start a fake Firefox, which exited with `returncode`
    if it is given. Each connection will raise or return the next of
    `outcomes`.

    Returns the options of each connection.
    """
    options = []

    def start_firefox():
        browser.proc = FakeFirefoxProcess(returncode)
        browser._current_port = 1

    def create_connection(url, **kwargs):
        options.append(kwargs)
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(browser, "_start_firefox", start_firefox)
    monkeypatch.setattr(firefox_bidi, "create_connection", create_connection)
    _fake_clock(monkeypatch)
    return options


def _fake_clock(monkeypatch):
    """Makes time.sleep() move time.monotonic() forward at once, instead of
    waiting.

    Returns the list that holds the current time.
    """
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", sleep)
    return now


def _refused():
    return ConnectionRefusedError(10061, "No connection could be made")


def test_firefox_is_connected_to_once_it_listens(monkeypatch, bidi_browser):
    firefox = FakeFirefox()
    options = _fake_start(
        monkeypatch, bidi_browser, [_refused(), _refused(), firefox]
    )

    bidi_browser._connect_ws()

    # Firefox refuses an Origin header, and never answers with a
    # subprotocol, which websocket-client would then require.
    assert options == [{"timeout": 10, "suppress_origin": True}] * 3
    assert firefox.methods == [
        "session.status", "session.new", "session.subscribe",
        "browsingContext.getTree",
    ]
    assert bidi_browser._session_id == "session"
    assert bidi_browser._context_id == "tab"
    assert bidi_browser._downloads_reported is True


def test_firefox_that_refuses_the_download_event_is_used(
    monkeypatch, bidi_browser, caplog,
):
    # Firefox 143 and older answer that the event is not valid.
    _fake_start(
        monkeypatch, bidi_browser,
        [FakeFirefox(errors={"session.subscribe": "invalid argument"})],
    )

    with caplog.at_level(logging.DEBUG, logger=firefox_bidi.__name__):
        bidi_browser._connect_ws()

    assert bidi_browser._context_id == "tab"
    assert bidi_browser._downloads_reported is False
    assert "refused to report downloads" in caplog.text
    assert "invalid argument" in caplog.text


def test_firefox_is_asked_once_for_a_session(monkeypatch, bidi_browser):
    options = _fake_start(
        monkeypatch, bidi_browser,
        [FakeFirefox(errors={"session.new": "session not created"}),
         FakeFirefox()],
    )

    with pytest.raises(BrowserError, match="session not created"):
        bidi_browser._connect_ws()

    assert len(options) == 1


@pytest.mark.parametrize("second, error", [
    (FakeFirefox(), None),
    (FakeFirefox(unanswered={"session.new"}), BrowserTimeoutError),
], ids=["second start", "too slow twice"])
def test_firefox_that_does_not_finish_starting_is_started_again(
    monkeypatch, bidi_browser, second, error,
):
    # Firefox keeps the session that it was too slow to open, and would
    # refuse a new one: it will be closed and started again instead, once.
    options = _fake_start(
        monkeypatch, bidi_browser,
        [FakeFirefox(unanswered={"session.new"}), second],
    )
    stops = []
    monkeypatch.setattr(bidi_browser, "__exit__", lambda: stops.append(1))

    if error:
        with pytest.raises(error, match="did not finish starting"):
            bidi_browser._connect_ws()
    else:
        bidi_browser._connect_ws()
        assert bidi_browser._session_id == "session"

    assert len(options) == 2
    assert stops == [1]


def test_firefox_slow_to_answer_the_download_event_is_used(
    monkeypatch, bidi_browser,
):
    # An unanswered session.subscribe is not a refusal of the event.
    options = _fake_start(
        monkeypatch, bidi_browser,
        [FakeFirefox(unanswered={"session.subscribe"}), FakeFirefox()],
    )
    stops = []
    monkeypatch.setattr(bidi_browser, "__exit__", lambda: stops.append(1))

    bidi_browser._connect_ws()

    assert bidi_browser._context_id == "tab"
    assert bidi_browser._downloads_reported is True
    assert len(options) == 1
    assert stops == []


def test_firefox_that_gave_a_session_is_not_started_again(
    monkeypatch, bidi_browser,
):
    # Firefox started: it is only slow, and another one would be as slow.
    options = _fake_start(
        monkeypatch, bidi_browser,
        [FakeFirefox(unanswered={"browsingContext.getTree"}), FakeFirefox()],
    )
    stops = []
    monkeypatch.setattr(bidi_browser, "__exit__", lambda: stops.append(1))

    with pytest.raises(BrowserTimeoutError, match="did not finish starting"):
        bidi_browser._connect_ws()

    assert len(options) == 1
    assert stops == []


START_TIMEOUT_ERROR = "Firefox did not finish starting within {:g} seconds. "


@pytest.mark.parametrize("start_timeout, first_wait", [
    (START_TIMEOUT, firefox_bidi.SESSION_TIMEOUT),
    (300, firefox_bidi.SESSION_TIMEOUT),
    (5, 5),
])
def test_second_firefox_is_waited_for_the_start_timeout(
    monkeypatch, bidi_browser, start_timeout, first_wait,
):
    # The first Firefox is started again if it does not give a session
    # within a few seconds, as it may never give it. The second one may only
    # be slow, as on the first start on a new machine.
    bidi_browser.start_timeout = start_timeout
    first = FakeFirefox(unanswered={"session.new"})
    second = FakeFirefox(unanswered={"session.new"})
    _fake_start(monkeypatch, bidi_browser, [first, second])
    monkeypatch.setattr(bidi_browser, "__exit__", lambda: None)

    with pytest.raises(BrowserTimeoutError) as excinfo:
        bidi_browser._connect_ws()

    assert str(excinfo.value) == (
        START_TIMEOUT_ERROR.format(start_timeout) + START_TIMEOUT_HINT
    )
    assert first.waits == [
        ("session.status", first_wait), ("session.new", first_wait),
    ]
    assert second.waits == [
        ("session.status", start_timeout), ("session.new", start_timeout),
    ]


@pytest.mark.parametrize("start_timeout, short_wait", [(300, 10), (5, 5)])
def test_started_firefox_is_waited_for_the_start_timeout(
    monkeypatch, bidi_browser, start_timeout, short_wait,
):
    bidi_browser.start_timeout = start_timeout
    firefox = FakeFirefox(unanswered={"browsingContext.getTree"})
    _fake_start(monkeypatch, bidi_browser, [firefox])

    with pytest.raises(BrowserTimeoutError) as excinfo:
        bidi_browser._connect_ws()

    assert str(excinfo.value) == (
        START_TIMEOUT_ERROR.format(start_timeout) + START_TIMEOUT_HINT
    )
    # session.subscribe keeps its 10 seconds at most: Firefox can start
    # without its answer.
    assert firefox.waits == [
        ("session.status", short_wait), ("session.new", short_wait),
        ("session.subscribe", short_wait),
        ("browsingContext.getTree", start_timeout),
    ]


def test_windows_of_firefox_are_waited_for_the_start_timeout(
    monkeypatch, bidi_browser,
):
    bidi_browser.start_timeout = 300
    bidi_browser.max_concurrency = 2
    firefox = FakeFirefox(unanswered={"browsingContext.create"})

    class FakeConnection:
        def __init__(self, ws):
            pass

        def channel(self):
            return firefox

    monkeypatch.setattr(
        bidi_browser, "_connect_ws",
        lambda: setattr(bidi_browser, "_ws", firefox),
    )
    monkeypatch.setattr(firefox_bidi, "_SharedConnection", FakeConnection)
    monkeypatch.setattr(bidi_browser, "__exit__", lambda: None)

    with pytest.raises(BrowserTimeoutError) as excinfo:
        bidi_browser.__enter__()

    assert str(excinfo.value) == (
        START_TIMEOUT_ERROR.format(300) + START_TIMEOUT_HINT
    )
    assert firefox.waits == [("browsingContext.create", 300)]


def test_firefox_that_exited_is_not_waited_for(monkeypatch, bidi_browser):
    refused = _refused()
    # Firefox exits with code 69 when its port is already taken.
    options = _fake_start(monkeypatch, bidi_browser, [refused], returncode=69)

    with pytest.raises(BrowserError, match="exited with code 69") as excinfo:
        bidi_browser._connect_ws()

    assert len(options) == 1
    assert excinfo.value.__cause__ is refused


def test_firefox_connection_error_is_kept(monkeypatch, bidi_browser):
    errors = [_refused() for _ in range(1000)]
    options = _fake_start(monkeypatch, bidi_browser, list(errors))

    with pytest.raises(
        BrowserTimeoutError, match=f"port 1 within {START_TIMEOUT} seconds"
    ) as excinfo:
        bidi_browser._connect_ws()

    assert excinfo.value.__cause__ is errors[len(options) - 1]
    # One attempt every half second, from 0 to START_TIMEOUT seconds.
    assert len(options) == 2 * START_TIMEOUT + 1


# Part F: html2image waits for Chrome while it starts, unless it exited.

class FakeVersionAnswer:
    """The answer of Chrome to /json/version."""

    def json(self):
        return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser"}


def _fake_chrome_start(
    monkeypatch, browser, returncode=None, port=None, answer_at=None,
):
    """Makes `browser` start a fake Chrome, which exited with `returncode`
    if it is given. With `port`, Chrome wrote it in its profile. With
    `answer_at`, Chrome answers /json/version from that time on, but never
    accepts the WebSocket connection. Otherwise, it never answers.

    Returns the list that holds the current time.
    """
    now = _fake_clock(monkeypatch)

    def start_chrome():
        # As the real method, which does nothing if Chrome was started.
        if browser._user_data_dir is None:
            browser._user_data_dir = "profile"
            browser.proc = FakeFirefoxProcess(returncode)

    def get_current_port():
        if port is None:
            raise FileNotFoundError("DevToolsActivePort")
        browser._current_port = port
        return port

    def get(url, **kwargs):
        if answer_at is None or now[0] < answer_at:
            raise chrome_cdp.requests.ConnectTimeout(url)
        return FakeVersionAnswer()

    def create_connection(url, **kwargs):
        raise _refused()

    monkeypatch.setattr(browser, "_start_chrome", start_chrome)
    monkeypatch.setattr(browser, "_get_current_port", get_current_port)
    monkeypatch.setattr(chrome_cdp.requests, "get", get)
    monkeypatch.setattr(chrome_cdp, "create_connection", create_connection)
    return now


def test_chrome_that_exited_is_not_waited_for(monkeypatch, cdp_browser):
    now = _fake_chrome_start(monkeypatch, cdp_browser, returncode=21)

    with pytest.raises(BrowserError, match="exited with code 21") as excinfo:
        cdp_browser._connect_ws()

    assert not isinstance(excinfo.value, BrowserTimeoutError)
    assert now == [0]
    assert isinstance(excinfo.value.__cause__, FileNotFoundError)


@pytest.mark.parametrize("returncode, port, message", [
    (None, None, "did not open its remote debugging port"),
    (None, 9222, "on port 9222"),
    # The launched process handed over to another one, as Edge does on
    # Windows.
    (0, None, "did not open its remote debugging port"),
])
def test_chrome_is_waited_for_while_it_runs(
    monkeypatch, cdp_browser, returncode, port, message,
):
    now = _fake_chrome_start(monkeypatch, cdp_browser, returncode, port)

    with pytest.raises(
        BrowserTimeoutError, match=f"{message} within {START_TIMEOUT} seconds"
    ) as excinfo:
        cdp_browser._connect_ws()

    assert START_TIMEOUT <= now[0] < START_TIMEOUT + 1
    assert excinfo.value.__cause__ is not None
    assert str(excinfo.value).endswith(START_TIMEOUT_HINT)


def test_chrome_started_by_with_is_waited_for(monkeypatch, cdp_browser):
    now = _fake_chrome_start(monkeypatch, cdp_browser)
    monkeypatch.setattr(cdp_browser, "_stop_chrome", lambda: None)

    with pytest.raises(
        BrowserTimeoutError, match=f"within {START_TIMEOUT} seconds"
    ) as excinfo:
        cdp_browser.__enter__()

    assert START_TIMEOUT <= now[0] < START_TIMEOUT + 1
    assert str(excinfo.value).endswith(START_TIMEOUT_HINT)


def test_chrome_that_answered_is_waited_for_a_short_time(
    monkeypatch, cdp_browser,
):
    # Chrome took 50 seconds to start, then refuses the connection.
    now = _fake_chrome_start(monkeypatch, cdp_browser, port=9222, answer_at=50)

    with pytest.raises(
        BrowserTimeoutError,
        match=f"on port 9222 within {chrome_cdp.CONNECT_TIMEOUT} seconds",
    ) as excinfo:
        cdp_browser._connect_ws()

    assert 50 + chrome_cdp.CONNECT_TIMEOUT <= now[0]
    assert now[0] < 50 + chrome_cdp.CONNECT_TIMEOUT + 1
    assert isinstance(excinfo.value.__cause__, ConnectionRefusedError)


def test_window_of_a_started_chrome_is_waited_for_a_short_time(
    monkeypatch, tmp_path, cdp_browser,
):
    # Chrome was started, for example by `with`, before a window connects.
    cdp_browser._user_data_dir = str(tmp_path)
    now = _fake_chrome_start(monkeypatch, cdp_browser, port=9222)

    with pytest.raises(
        BrowserTimeoutError,
        match=f"on port 9222 within {chrome_cdp.CONNECT_TIMEOUT} seconds",
    ):
        cdp_browser._connect_ws(new_window=True)

    assert chrome_cdp.CONNECT_TIMEOUT <= now[0] < chrome_cdp.CONNECT_TIMEOUT + 1


# Part G: the longest waits for the browser to start and for a page to
# load can be set with an option or an environment variable.

TIMEOUT_OPTIONS = [
    ("browser_start_timeout", "HTML2IMAGE_BROWSER_START_TIMEOUT",
     "start_timeout", START_TIMEOUT),
    ("page_load_timeout", "HTML2IMAGE_PAGE_LOAD_TIMEOUT",
     "page_load_timeout", PAGE_LOAD_TIMEOUT),
]


@pytest.fixture
def no_timeout_variables(monkeypatch):
    monkeypatch.setattr(chrome_cdp, "find_chrome", lambda executable: "chrome")
    for _, variable, _, _ in TIMEOUT_OPTIONS:
        monkeypatch.delenv(variable, raising=False)


@pytest.mark.parametrize("option, variable, attribute, default",
                         TIMEOUT_OPTIONS)
@pytest.mark.parametrize("given, value, expected", [
    (None, None, "default"),
    (None, "45", 45),
    (None, "2.5", 2.5),
    (10, "45", 10),
    (0.5, None, 0.5),
])
def test_timeout_option_comes_from_the_argument_then_the_variable(
    monkeypatch, no_timeout_variables, option, variable, attribute, default,
    given, value, expected,
):
    if value is not None:
        monkeypatch.setenv(variable, value)

    hti = Html2Image(**{option: given})

    if expected == "default":
        expected = default
    assert getattr(hti.browser, attribute) == expected


@pytest.mark.parametrize("browser, module, finder", [
    ("chrome-headless", chrome, "_find_chrome"),
    ("edge-headless", edge, "_find_edge"),
    ("firefox-headless", firefox, "find_firefox"),
])
def test_legacy_browsers_get_the_timeouts(
    monkeypatch, no_timeout_variables, browser, module, finder,
):
    monkeypatch.setattr(module, finder, lambda executable: "browser")

    hti = Html2Image(
        browser=browser, browser_start_timeout=7, page_load_timeout=8,
    )

    assert hti.browser.start_timeout == 7
    assert hti.browser.page_load_timeout == 8


@pytest.mark.parametrize("option, variable, attribute, default",
                         TIMEOUT_OPTIONS)
@pytest.mark.parametrize(
    "value", [0, -1, "10", True, math.inf, math.nan, 86401, 1e9],
)
def test_invalid_timeout_option(
    no_timeout_variables, option, variable, attribute, default, value,
):
    with pytest.raises(ValueError, match=(
        f"^{option} must be a number of seconds greater than 0 and at "
        f"most 86400 \\(one day\\), got {re.escape(repr(value))}"
    )):
        Html2Image(**{option: value})


@pytest.mark.parametrize("option, variable, attribute, default",
                         TIMEOUT_OPTIONS)
@pytest.mark.parametrize("value", ["0", "-5", "abc", "inf", "nan", "86401"])
def test_invalid_timeout_variable(
    monkeypatch, no_timeout_variables, option, variable, attribute, default,
    value,
):
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match=(
        f"^{variable} must be a number of seconds greater than 0 and at "
        f"most 86400 \\(one day\\), got {re.escape(repr(value))}"
    )):
        Html2Image()


@pytest.mark.parametrize("option, variable, attribute, default",
                         TIMEOUT_OPTIONS)
def test_empty_timeout_variable_is_not_set(
    monkeypatch, no_timeout_variables, option, variable, attribute, default,
):
    # A CI often empties a variable to unset it.
    monkeypatch.setenv(variable, "")

    hti = Html2Image()

    assert getattr(hti.browser, attribute) == default


def test_highest_timeout_is_one_day(no_timeout_variables):
    hti = Html2Image(browser_start_timeout=86400, page_load_timeout=86400)

    assert hti.browser.start_timeout == hti.browser.page_load_timeout == 86400


def test_chrome_start_timeout_can_be_set(monkeypatch, cdp_browser):
    cdp_browser.start_timeout = 5
    now = _fake_chrome_start(monkeypatch, cdp_browser)

    with pytest.raises(BrowserTimeoutError, match="within 5 seconds") as excinfo:
        cdp_browser._connect_ws()

    assert 5 <= now[0] < 6
    assert str(excinfo.value).endswith(START_TIMEOUT_HINT)


def test_connection_is_retried_soon_while_chrome_starts(
    monkeypatch, cdp_browser,
):
    # Chrome answers from 0.25 seconds on, as it often does. Its first
    # answer should not wait until 0.5 seconds.
    now = _fake_chrome_start(
        monkeypatch, cdp_browser, port=9222, answer_at=0.25,
    )
    get = chrome_cdp.requests.get
    answers = []

    def get_and_note_answer(url, **kwargs):
        answer = get(url, **kwargs)
        answers.append(now[0])
        return answer

    monkeypatch.setattr(chrome_cdp.requests, "get", get_and_note_answer)

    with pytest.raises(BrowserTimeoutError):
        cdp_browser._connect_ws()

    assert 0.25 <= answers[0] < 0.4


def test_chrome_wait_after_its_answer_cannot_be_set(monkeypatch, cdp_browser):
    # The 15 seconds after Chrome answered do not depend on start_timeout,
    # so the error does not tell to change it.
    cdp_browser.start_timeout = 5
    _fake_chrome_start(monkeypatch, cdp_browser, port=9222, answer_at=0)

    with pytest.raises(BrowserTimeoutError) as excinfo:
        cdp_browser._connect_ws()

    assert str(excinfo.value) == (
        "Could not connect to the browser on port 9222 within "
        f"{chrome_cdp.CONNECT_TIMEOUT} seconds."
    )


def test_firefox_start_timeout_can_be_set(monkeypatch, bidi_browser):
    bidi_browser.start_timeout = 5
    errors = [_refused() for _ in range(100)]
    options = _fake_start(monkeypatch, bidi_browser, list(errors))

    with pytest.raises(BrowserTimeoutError, match="within 5 seconds") as excinfo:
        bidi_browser._connect_ws()

    assert len(options) == 2 * 5 + 1
    assert str(excinfo.value).endswith(START_TIMEOUT_HINT)


def test_chrome_page_load_timeout_can_be_set(monkeypatch, cdp_browser):
    cdp_browser.page_load_timeout = 7
    cdp_browser._ws = FakeWebSocket()
    timeouts = []

    def wait_for_navigation(nav_id, timeout):
        timeouts.append(timeout)
        return {"result": {}}

    monkeypatch.setattr(
        cdp_browser, "_wait_for_navigation_complete", wait_for_navigation
    )

    cdp_browser._navigate("http://127.0.0.1:1/")

    assert timeouts == [7]


def test_firefox_page_load_timeout_can_be_set(monkeypatch, bidi_browser):
    bidi_browser.page_load_timeout = 7
    bidi_browser._ws = FakeWebSocket()
    timeouts = []

    def recv_until(predicate, timeout):
        timeouts.append(timeout)
        raise BrowserTimeoutError(f"Timed out after {timeout}s")

    monkeypatch.setattr(bidi_browser, "_bidi_recv_until", recv_until)

    with pytest.raises(PageLoadTimeoutError) as excinfo:
        bidi_browser._navigate("http://127.0.0.1:1/")

    assert timeouts == [7]
    assert str(excinfo.value) == (
        "The page did not finish loading within 7 seconds. "
        f"{PAGE_LOAD_TIMEOUT_HINT}"
    )


# Part F: the legacy browsers, which take one screenshot per command, raise
# an error when they save no image.

# Edge uses the same code as Chrome, so only Chrome is tested here.
@pytest.fixture(params=["chrome", "firefox"])
def legacy_browser(request, monkeypatch):
    if request.param == "chrome":
        monkeypatch.setattr(
            chrome, "_find_chrome", lambda executable: "chrome"
        )
        return chrome.ChromeHeadless()
    monkeypatch.setattr(firefox, "find_firefox", lambda executable: "firefox")
    return firefox.FirefoxHeadlessScreenshot()


def _save_screenshot(command, image=b"image"):
    """Saves `image` where the legacy browser run by `command` would."""
    [option] = [arg for arg in command if arg.startswith("--screenshot=")]
    with open(option[len("--screenshot="):], "wb") as f:
        f.write(image)


def _fake_legacy_run(monkeypatch, saves=False, timeout=False):
    """Replaces the browser with a fake one. If `saves`, it saves an image.
    If `timeout`, it does not exit in time, after saving if `saves`.

    Returns a list that will receive each timeout given to the fake
    browser.
    """
    timeouts = []

    def fake_run(command, **kwargs):
        timeouts.append(kwargs["timeout"])
        if saves:
            _save_screenshot(command, b"new image")
        if timeout:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    return timeouts


def test_legacy_image_replaces_the_earlier_one(
    monkeypatch, tmp_path, legacy_browser,
):
    (tmp_path / "screenshot.png").write_bytes(b"earlier image")
    _fake_legacy_run(monkeypatch, saves=True)

    legacy_browser.screenshot("about:blank", str(tmp_path))

    assert os.listdir(tmp_path) == ["screenshot.png"]
    assert (tmp_path / "screenshot.png").read_bytes() == b"new image"


@pytest.mark.parametrize("saves, timeout, error, message", [
    (False, False, BrowserError, "exited without saving"),
    (False, True, BrowserTimeoutError, "was stopped"),
    # The browser is stopped after it started saving the image.
    (True, True, BrowserTimeoutError, "was stopped"),
])
def test_legacy_failure_keeps_the_earlier_image(
    monkeypatch, tmp_path, legacy_browser, saves, timeout, error, message,
):
    (tmp_path / "screenshot.png").write_bytes(b"earlier image")
    _fake_legacy_run(monkeypatch, saves=saves, timeout=timeout)

    with pytest.raises(error, match=message) as excinfo:
        legacy_browser.screenshot("http://127.0.0.1:1/", str(tmp_path))

    assert excinfo.type is error
    assert "screenshot.png'" in str(excinfo.value)
    assert os.listdir(tmp_path) == ["screenshot.png"]
    assert (tmp_path / "screenshot.png").read_bytes() == b"earlier image"


def test_legacy_image_open_in_another_program(
    monkeypatch, tmp_path, legacy_browser,
):
    (tmp_path / "screenshot.png").write_bytes(b"earlier image")
    _fake_legacy_run(monkeypatch, saves=True)

    # What Windows does while another program has the image open.
    def replace(src, dst):
        raise PermissionError(13, "Access is denied", src, None, dst)

    monkeypatch.setattr(os, "replace", replace)

    with pytest.raises(PermissionError) as excinfo:
        legacy_browser.screenshot("about:blank", str(tmp_path))

    output_file = str(tmp_path / "screenshot.png")
    assert str(excinfo.value).startswith(
        f"Could not save the image as {output_file!r}."
    )
    assert ".tmp" not in str(excinfo.value)
    assert os.listdir(tmp_path) == ["screenshot.png"]
    assert (tmp_path / "screenshot.png").read_bytes() == b"earlier image"


def test_firefox_headless_refuses_jpeg(monkeypatch, tmp_path):
    monkeypatch.setattr(firefox, "find_firefox", lambda executable: "firefox")

    with pytest.raises(ValueError, match=(
        "^firefox-headless does not support JPEG output: Firefox .*"
        "browser='firefox' for JPEG support\\.$"
    )):
        firefox.FirefoxHeadlessScreenshot().screenshot(
            "about:blank", str(tmp_path), "page.jpg",
        )


def test_legacy_timeout_is_the_sum_of_the_timeouts(
    monkeypatch, tmp_path, legacy_browser,
):
    legacy_browser.start_timeout = 7
    legacy_browser.page_load_timeout = 8.5
    timeouts = _fake_legacy_run(monkeypatch, timeout=True)

    with pytest.raises(BrowserTimeoutError) as excinfo:
        legacy_browser.screenshot("http://127.0.0.1:1/", str(tmp_path))

    assert timeouts == [15.5]
    message = str(excinfo.value)
    assert "within 15.5 seconds" in message
    assert START_TIMEOUT_HINT in message
    assert PAGE_LOAD_TIMEOUT_HINT in message


# With a browser.

def _make_hti(browser, tmp_path, **options):
    try:
        return Html2Image(
            browser=browser,
            output_path=str(tmp_path),
            size=(320, 240),
            disable_logging=True,
            **options,
        )
    except FileNotFoundError:
        pytest.skip(f"'{browser}' executable not found on this machine")


def _browser_pid(hti):
    """Returns the process ID of the browser of `hti`."""
    if isinstance(hti.browser, chrome_cdp.ChromeCDP):
        return hti.browser._browser_pid
    return hti.browser.proc.pid


def _assert_screenshot_works(hti):
    [path] = hti.screenshot(
        html_str='<body style="margin:0;background:blue"></body>',
        save_as="after.png",
    )
    assert Image.open(path).convert("RGB").getpixel((10, 10)) == (0, 0, 255)


@pytest.mark.parametrize("browser", BROWSERS)
def test_page_errors_keep_the_browser(tmp_path, browser, download_url):
    hti = _make_hti(browser, tmp_path)
    page = '<body><div id="card">card</div></body>'
    failures = [
        (PageLoadError, dict(url=download_url)),
        (PageLoadError, dict(url="example.com")),
        (ValueError, dict(url="http://[malformed")),
        (ValueError, dict(html_str=page, selector="div[")),
        (PageLoadError, dict(url="example.com", full_page=True)),
        (CaptureTooLargeError, dict(
            html_str=page, full_page=True, full_page_max_pixels=1000,
        )),
    ]

    with hti:
        pid = _browser_pid(hti)

        for error_class, options in failures:
            with pytest.raises(error_class):
                hti.screenshot(save_as="failed.png", **options)
                pytest.fail(f"No {error_class.__name__} with {options}")

            assert _browser_pid(hti) == pid, options

        _assert_screenshot_works(hti)
        # Leaves the browser the time to save the downloaded file, if it
        # does, before it is closed.
        time.sleep(1)


def test_firefox_download_reported_too_late(tmp_path, download_url):
    hti = _make_hti("firefox", tmp_path)

    with hti:
        browser = hti.browser
        if browser._downloads_reported:
            # Firefox will not report the download, as when it reports it
            # after the navigation has been checked.
            browser._bidi_expect_ok(browser._bidi_send(
                "session.unsubscribe", events=[firefox_bidi.DOWNLOAD_EVENT]
            ))

        with pytest.raises(PageLoadError, match="did not load a page"):
            hti.screenshot(url=download_url, save_as="download.png")

        assert not os.path.exists(tmp_path / "download.png")
        # Leaves Firefox the time to save the downloaded file, if it does,
        # before it is closed.
        time.sleep(1)


def _kill(pid):
    os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))


@pytest.mark.parametrize("browser", BROWSERS)
def test_lost_browser_is_restarted_once(tmp_path, browser):
    hti = _make_hti(browser, tmp_path)

    with hti:
        pid = _browser_pid(hti)
        _kill(pid)
        assert _port_is_closed(hti.browser._current_port)

        with pytest.raises(BrowserError) as excinfo:
            hti.screenshot(html_str="<p>lost</p>", save_as="lost.png")

        # The error of the system is kept. Its type depends on the system.
        assert excinfo.value.__cause__ is not None
        new_pid = _browser_pid(hti)
        assert new_pid != pid

        _assert_screenshot_works(hti)
        _assert_screenshot_works(hti)
        assert _browser_pid(hti) == new_pid


def _port_is_closed(port, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            return True
        time.sleep(0.2)
    return False


def test_firefox_closes_by_itself(monkeypatch, tmp_path):
    hti = _make_hti("firefox", tmp_path)

    with hti:
        _assert_screenshot_works(hti)
        browser = hti.browser
        process, profile_dir = browser.proc, browser._profile_dir
        # Records whether Firefox was still running when html2image was
        # about to stop it.
        running = []
        shutdown = browser._shutdown_process_tree

        def record_and_shutdown():
            running.append(process.poll() is None)
            shutdown()

        monkeypatch.setattr(
            browser, "_shutdown_process_tree", record_and_shutdown
        )

    assert running == [False]
    assert process.returncode == 0
    assert not os.path.exists(profile_dir)


@pytest.mark.parametrize("browser", ["chrome", "edge"])
def test_browser_that_does_not_close_is_killed(monkeypatch, tmp_path, browser):
    hti = _make_hti(browser, tmp_path)

    with hti:
        port = hti.browser._current_port
        profile_dir = hti.browser._user_data_dir
        # The browser is not asked to close, as if it took too long.
        send = hti.browser.cdp_send
        monkeypatch.setattr(
            hti.browser, "cdp_send",
            lambda method, **params: None if method == "Browser.close"
            else send(method, **params),
        )
        wait_for_close = hti.browser._wait_for_close
        monkeypatch.setattr(
            hti.browser, "_wait_for_close",
            lambda: wait_for_close(timeout=0.5),
        )

    assert _port_is_closed(port)
    assert not os.path.exists(profile_dir)


@pytest.mark.parametrize("browser", ["chrome", "edge"])
def test_profile_is_removed_after_closing(tmp_path, browser):
    hti = _make_hti(browser, tmp_path)

    with hti:
        _assert_screenshot_works(hti)
        profile_dir = hti.browser._user_data_dir

    assert not os.path.exists(profile_dir)


LEGACY_BROWSERS = ["chrome-headless", "edge-headless", "firefox-headless"]


@pytest.mark.parametrize("browser", LEGACY_BROWSERS)
def test_legacy_unreachable_page_is_browser_error(
    tmp_path, browser, closed_port_url,
):
    # Firefox will not exit when the page cannot be reached: shorter
    # timeouts will keep the test fast.
    hti = _make_hti(
        browser, tmp_path, browser_start_timeout=5, page_load_timeout=5,
    )

    with pytest.raises(BrowserError):
        hti.screenshot(url=closed_port_url, save_as="unreachable.png")

    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("browser", LEGACY_BROWSERS)
def test_legacy_browser_is_stopped_after_the_timeout(
    monkeypatch, tmp_path, browser, unresponsive_url,
):
    # The profile of Firefox will be created in this folder.
    temp_dir = tmp_path / "temp"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))
    hti = _make_hti(
        browser, tmp_path, browser_start_timeout=3, page_load_timeout=2,
    )

    start = time.monotonic()
    with pytest.raises(BrowserTimeoutError, match="within 5 seconds"):
        hti.screenshot(url=unresponsive_url, save_as="unresponsive.png")

    assert time.monotonic() - start < 15
    assert os.listdir(tmp_path) == ["temp"]
    assert not any(temp_dir.iterdir())
