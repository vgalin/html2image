import sys
import types
import warnings

import pytest

import html2image.cli as cli
from html2image.browsers.browser import (
    PAGE_LOAD_TIMEOUT_HINT,
    START_TIMEOUT_HINT,
)
from html2image.browsers.search_utils import ENV_VAR_LOOKUP_TOGGLE
from html2image.exceptions import (
    BrowserError,
    BrowserNotFoundError,
    BrowserTimeoutError,
    CaptureTooLargeError,
    ElementNotFoundError,
    FullPageWarning,
    PageLoadError,
    PageLoadTimeoutError,
)


HTML = ["--html-string", "<h1>Title</h1>"]


@pytest.fixture
def fake(monkeypatch):
    """Replace Html2Image with a fake one, which records how the command
    uses it, and return the record.

    `result` is returned by `screenshot()` and `pdf()`, or called first
    if it is a function, to raise an error or give a warning.
    """
    record = types.SimpleNamespace(
        init_kwargs=None,
        init_error=None,
        method=None,
        call_kwargs=None,
        result=["fake.png"],
    )

    class FakeHtml2Image:
        def __init__(self, **kwargs):
            record.init_kwargs = kwargs
            if record.init_error:
                raise record.init_error
            self.browser = types.SimpleNamespace()

        def _save(self, method, kwargs):
            record.method = method
            record.call_kwargs = kwargs
            if callable(record.result):
                return record.result()
            return record.result

        def screenshot(self, **kwargs):
            return self._save("screenshot", kwargs)

        def pdf(self, **kwargs):
            return self._save("pdf", kwargs)

    monkeypatch.setattr(cli, "Html2Image", FakeHtml2Image)
    return record


@pytest.fixture
def hti(monkeypatch):
    """Return a function that runs the command with the given arguments,
    and returns its exit code.
    """
    monkeypatch.delenv(ENV_VAR_LOOKUP_TOGGLE, raising=False)

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["hti", *args])
        try:
            cli.main()
        except SystemExit as exit:
            return exit.code
        return 0

    return run


def raises(error):
    def fail():
        raise error
    return fail


def test_cli_forwards_cdp_port_for_chrome(fake, hti):
    assert hti("--browser", "chrome", "--cdp-port", "9555", *HTML) == 0

    assert fake.init_kwargs["browser"] == "chrome"
    assert fake.init_kwargs["browser_cdp_port"] == 9555


def test_cli_does_not_forward_cdp_port_for_chrome_headless(
    fake, hti, capsys
):
    assert hti(
        "--browser", "chrome-headless", "--cdp-port", "9555", *HTML
    ) == 0

    assert fake.init_kwargs["browser"] == "chrome-headless"
    assert "browser_cdp_port" not in fake.init_kwargs
    assert capsys.readouterr().err == (
        "Warning: --cdp-port is ignored: chrome-headless does not use "
        "CDP.\n"
    )


def test_cli_forwards_bidi_port_for_firefox_bidi(fake, hti):
    assert hti("--browser", "firefox-bidi", "--bidi-port", "9333", *HTML) == 0

    assert fake.init_kwargs["browser"] == "firefox-bidi"
    assert fake.init_kwargs["browser_bidi_port"] == 9333


def test_cli_does_not_forward_bidi_port_for_chrome(fake, hti, capsys):
    assert hti("--browser", "chrome", "--bidi-port", "9333", *HTML) == 0

    assert fake.init_kwargs["browser"] == "chrome"
    assert "browser_bidi_port" not in fake.init_kwargs
    assert capsys.readouterr().err == (
        "Warning: --bidi-port is ignored: chrome does not use BiDi.\n"
    )


@pytest.mark.parametrize(
    "args, init_kwargs",
    [
        (["--browser-start-timeout", "5"], {"browser_start_timeout": 5}),
        (["--page-load-timeout", "2.5"], {"page_load_timeout": 2.5}),
        (
            ["--allow-scripts-to-read-files"],
            {"allow_scripts_to_read_files": True},
        ),
        (["--no-add-doctype"], {"add_doctype": False}),
        (["--no-wrap-html"], {"wrap_html": False}),
        (
            ["--custom-flags=--no-sandbox", "--custom-flags=--disable-gpu"],
            {"custom_flags": ["--no-sandbox", "--disable-gpu"]},
        ),
    ],
)
def test_cli_forwards_instance_options(fake, hti, args, init_kwargs):
    assert hti(*HTML, *args) == 0

    for key, value in init_kwargs.items():
        assert fake.init_kwargs[key] == value


@pytest.mark.parametrize(
    "args, call_kwargs",
    [
        (["--selector", "#a", "#b"], {"selector": ["#a", "#b"]}),
        (
            ["--selector", "#a", "--selector-padding", "8"],
            {"selector_padding": 8},
        ),
        (["--selector", "#a", "--skip-missing"], {"skip_missing": True}),
        (["--full-page"], {"full_page": True}),
        (
            ["--full-page", "--full-page-profile", "robust"],
            {"full_page_profile": "robust"},
        ),
    ],
)
def test_cli_forwards_screenshot_options(fake, hti, args, call_kwargs):
    assert hti(*HTML, *args) == 0

    assert fake.method == "screenshot"
    for key, value in call_kwargs.items():
        assert fake.call_kwargs[key] == value


def test_cli_leaves_the_library_defaults(fake, hti):
    assert hti(*HTML) == 0

    for key in (
        "browser_start_timeout", "page_load_timeout", "browser_cdp_port",
        "browser_bidi_port",
    ):
        assert key not in fake.init_kwargs
    assert fake.init_kwargs["allow_scripts_to_read_files"] is False
    assert fake.init_kwargs["add_doctype"] is True
    assert fake.init_kwargs["wrap_html"] is True
    assert fake.method == "screenshot"
    for key in ("save_as", "selector", "full_page_profile"):
        assert key not in fake.call_kwargs


def test_cli_saves_pdf_files(fake, hti, capsys):
    fake.result = ["page.pdf"]

    assert hti(
        *HTML, "--pdf", "--paper-size", "Letter", "--landscape",
        "--margin", "5mm 1cm", "-S", "page.pdf",
    ) == 0

    assert fake.method == "pdf"
    assert fake.call_kwargs == {
        "url": [],
        "html_file": [],
        "html_str": ["<h1>Title</h1>"],
        "css_file": [],
        "css_str": [],
        "other_file": [],
        "save_as": ["page.pdf"],
        "paper_size": "Letter",
        "landscape": True,
        "margin": "5mm 1cm",
    }
    assert capsys.readouterr().out == (
        "Successfully created 1 PDF file(s):\n  page.pdf\n"
    )


def test_cli_leaves_the_pdf_defaults(fake, hti):
    assert hti(*HTML, "--pdf") == 0

    assert fake.method == "pdf"
    for key in ("save_as", "paper_size", "landscape", "margin", "size"):
        assert key not in fake.call_kwargs


def test_cli_reads_paper_size_as_width_and_height(fake, hti):
    assert hti(*HTML, "--pdf", "--paper-size", "10cm,15cm") == 0

    assert fake.call_kwargs["paper_size"] == ("10cm", "15cm")


@pytest.mark.parametrize(
    "args, message",
    [
        ([], "no source given"),
        (["--css-file", "style.css"], "no source given"),
        (HTML + ["-S"], "expected at least one argument"),
        (
            HTML + ["--pdf", "--size", "100,100"],
            "--size cannot be used with --pdf",
        ),
        (
            HTML + ["--pdf", "--selector", "#a"],
            "--selector cannot be used with --pdf",
        ),
        (
            HTML + ["--pdf", "--full-page"],
            "--full-page cannot be used with --pdf",
        ),
        (HTML + ["--paper-size", "A4"], "--paper-size only works with --pdf"),
        (HTML + ["--landscape"], "--landscape only works with --pdf"),
        (HTML + ["--margin", "1cm"], "--margin only works with --pdf"),
        (HTML + ["-S", "page.PDF"], "page.PDF: add --pdf to save PDF files"),
        (
            HTML + ["--pdf", "-S", "page.png"],
            "page.png: --pdf only saves PDF files, give a name that ends "
            "with .pdf",
        ),
        (
            HTML + ["--selector-padding", "4"],
            "--selector-padding only works with --selector",
        ),
        (
            HTML + ["--skip-missing"],
            "--skip-missing only works with --selector",
        ),
        (
            HTML + ["--full-page-profile", "fast"],
            "--full-page-profile only works with --full-page",
        ),
        (
            HTML + ["--no-wrap-html", "--css-string", "p { color: red }"],
            "--css-string cannot be used with --no-wrap-html",
        ),
        (HTML + ["--page-load-timeout", "abc"], "invalid float value"),
        (
            HTML + ["--pdf", "--paper-size", "1cm,2cm,3cm"],
            "Paper size should be a name or W,H",
        ),
    ],
)
def test_cli_refuses_wrong_usage(fake, hti, capsys, args, message):
    assert hti(*args) == 2

    output = capsys.readouterr()
    assert output.out == ""
    assert "hti: error: " in output.err
    assert message in output.err
    assert fake.init_kwargs is None


@pytest.mark.parametrize(
    "error, message",
    [
        (
            BrowserNotFoundError("Could not find a Chrome executable."),
            "Could not find a Chrome executable.\n"
            "Give the path of the browser with --browser-executable.",
        ),
        (FileNotFoundError("page.html"), "File not found: page.html"),
        (
            FileNotFoundError(2, "No such file or directory", "style.css"),
            "File not found: style.css",
        ),
        (BrowserError("The browser was lost."), "The browser was lost."),
        (
            BrowserTimeoutError("The browser did not answer."),
            "The browser did not answer.",
        ),
        (PageLoadError("Navigation failed."), "Navigation failed."),
        (
            PageLoadTimeoutError("The page did not finish loading."),
            "The page did not finish loading.",
        ),
        (ValueError("Invalid paper size."), "Invalid paper size."),
        (ImportError("pyvips is required."), "pyvips is required."),
        (
            PermissionError(
                "Could not save the image as 'page.png'. The file may be "
                "open in another program."
            ),
            "Could not save the image as 'page.png'. The file may be open "
            "in another program.",
        ),
        (RuntimeError("boom"), "An unexpected error occurred: boom"),
    ],
)
def test_cli_reports_errors(fake, hti, capsys, error, message):
    fake.result = raises(error)

    assert hti(*HTML) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"Error: {message}\n"


@pytest.mark.parametrize(
    "error, message",
    [
        (
            BrowserNotFoundError("Could not find a Chrome executable."),
            "Could not find a Chrome executable.\n"
            "Give the path of the browser with --browser-executable.",
        ),
        (
            ValueError("page_load_timeout must be a number of seconds."),
            "page_load_timeout must be a number of seconds.",
        ),
    ],
)
def test_cli_reports_errors_of_the_instance(
    fake, hti, capsys, error, message
):
    fake.init_error = error

    assert hti(*HTML) == 1

    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"Error: {message}\n"


def test_cli_does_not_suggest_browser_executable_for_a_variable(
    fake, hti, capsys, monkeypatch
):
    # The variables that give the browser then come before
    # --browser-executable.
    message = (
        "The HTML2IMAGE_CHROME_BIN environment variable gives 'C:/nothere', "
        "which is not an executable file or a command found in PATH."
    )
    fake.init_error = BrowserNotFoundError(message)
    monkeypatch.setenv(ENV_VAR_LOOKUP_TOGGLE, "1")

    assert hti(*HTML) == 1

    assert capsys.readouterr().err == f"Error: {message}\n"


@pytest.mark.parametrize(
    "error",
    [
        ElementNotFoundError(
            'Nothing to capture for "#b" (b.png).',
            paths=["a.png"], missing=[("#b", "b.png")],
        ),
        CaptureTooLargeError(
            'Too large to be captured in one go: "#b" (b.png).',
            paths=["a.png"], too_large=[("#b", "b.png")],
        ),
    ],
)
def test_cli_lists_the_saved_images_before_the_error(
    fake, hti, capsys, error
):
    fake.result = raises(error)

    assert hti(*HTML, "--selector", "#a", "#b") == 1

    output = capsys.readouterr()
    assert output.out == "Successfully created 1 image(s):\n  a.png\n"
    assert output.err == f"Error: {error}\n"


def test_cli_quiet_hides_the_saved_images(fake, hti, capsys):
    fake.result = raises(ElementNotFoundError(
        'Nothing to capture for "#b" (b.png).',
        paths=["a.png"], missing=[("#b", "b.png")],
    ))

    assert hti(*HTML, "--selector", "#a", "#b", "--quiet") == 1
    assert capsys.readouterr().out == ""

    fake.result = ["a.png"]

    assert hti(*HTML, "--quiet") == 0
    assert capsys.readouterr().out == ""


def test_cli_shows_full_page_warnings(fake, hti, capsys):
    def save():
        warnings.warn("page.png may be wrong in places.", FullPageWarning)
        return ["page.png"]

    fake.result = save

    assert hti(*HTML, "--full-page") == 0

    output = capsys.readouterr()
    assert output.out == "Successfully created 1 image(s):\n  page.png\n"
    assert output.err == "Warning: page.png may be wrong in places.\n"


def test_cli_verbose_names_the_pdf_call(fake, hti, capsys):
    fake.result = ["document.pdf"]

    assert hti(*HTML, "--pdf", "--verbose") == 0

    output = capsys.readouterr().out
    assert "--- PDF Call Arguments ---" in output
    assert "Screenshot" not in output


def test_timeout_hints_name_the_options_of_the_command():
    assert "--browser-start-timeout" in START_TIMEOUT_HINT
    assert "--page-load-timeout" in PAGE_LOAD_TIMEOUT_HINT
