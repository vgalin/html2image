"""Runs the legacy browsers, which take one screenshot per command."""

from .browser import PAGE_LOAD_TIMEOUT_HINT, START_TIMEOUT_HINT
from ..exceptions import BrowserError, BrowserTimeoutError

from contextlib import suppress
import os
import subprocess
import uuid


def temporary_path(output_file):
    """ Returns a new, unique path next to `output_file`, with the same
    extension, because the browsers choose the image format from the
    extension.
    """
    root, extension = os.path.splitext(output_file)
    return f'{root}.{uuid.uuid4().hex}.tmp{extension}'


def run_screenshot(command, temp_file, output_file, timeout, **run_kwargs):
    """ Runs `command`, which will make the browser save `temp_file`. Then
    moves `temp_file` to `output_file`, replacing an earlier image with the
    same name.

    `timeout` is the longest wait, in seconds, for the browser to start,
    load the page, save the screenshot and exit. The legacy browser
    classes pass the sum of their `start_timeout` and `page_load_timeout`.

    If the screenshot fails, an earlier `output_file` will be left as it
    was, and `temp_file` will be removed if possible.

    Raises
    ------
    - `BrowserTimeoutError`
        + If the browser does not exit within `timeout` seconds. It will
          then be stopped.
    - `BrowserError`
        + If the browser exits without saving `temp_file`.
    - `PermissionError`
        + If `output_file` cannot be replaced, for example on Windows
          while another program has it open.
    """
    try:
        try:
            result = subprocess.run(command, timeout=timeout, **run_kwargs)
        except subprocess.TimeoutExpired:
            raise BrowserTimeoutError(
                f'The browser did not finish the screenshot {output_file!r} '
                f'within {timeout} seconds (browser_start_timeout plus '
                'page_load_timeout) and was stopped. The page may be too slow '
                'to load, or may not be reachable at all. '
                f'{START_TIMEOUT_HINT} {PAGE_LOAD_TIMEOUT_HINT}'
            ) from None

        if not os.path.isfile(temp_file):
            raise BrowserError(
                f'The browser exited without saving {output_file!r} '
                f'(exit code {result.returncode}). The page may not have '
                'loaded: chrome-headless, edge-headless and firefox-headless '
                "cannot tell whether it did. With browser='chrome', 'edge' "
                "or 'firefox', html2image will give a more precise error."
            )
        try:
            os.replace(temp_file, output_file)
        except PermissionError as error:
            raise PermissionError(
                f'Could not save the image as {output_file!r}. The file may '
                'be open in another program.'
            ) from error
    finally:
        # If the browser was stopped after it started saving the image, or
        # if the move failed, the temporary file will be removed, complete
        # or not. A file that cannot be removed will be left, so that the
        # error of the screenshot is raised, not an error of the cleanup.
        with suppress(OSError):
            os.remove(temp_file)
