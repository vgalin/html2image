"""Runs the legacy browsers, which take one screenshot per command."""

from ..exceptions import BrowserError, BrowserTimeoutError

from contextlib import suppress
import os
import subprocess
import uuid

# The longest wait, in seconds, for the browser to start, load the page,
# save the screenshot and exit.
SCREENSHOT_TIMEOUT = 60


def temporary_path(output_file):
    """ Returns a new, unique path next to `output_file`, with the same
    extension, because the browsers choose the image format from the
    extension.
    """
    root, extension = os.path.splitext(output_file)
    return f'{root}.{uuid.uuid4().hex}.tmp{extension}'


def run_screenshot(command, temp_file, output_file, **run_kwargs):
    """ Runs `command`, which will make the browser save `temp_file`. Then
    moves `temp_file` to `output_file`, replacing an earlier image with the
    same name.

    If the screenshot fails, an earlier `output_file` will be left as it
    was, and `temp_file` will be removed.

    Raises
    ------
    - `BrowserTimeoutError`
        + If the browser does not exit within `SCREENSHOT_TIMEOUT`
          seconds. It will then be stopped.
    - `BrowserError`
        + If the browser exits without saving `temp_file`.
    """
    try:
        try:
            result = subprocess.run(
                command, timeout=SCREENSHOT_TIMEOUT, **run_kwargs
            )
        except subprocess.TimeoutExpired:
            raise BrowserTimeoutError(
                f'The browser did not finish the screenshot {output_file!r} '
                f'within {SCREENSHOT_TIMEOUT} seconds and was stopped. The '
                'page may be too slow to load, or may never answer.'
            ) from None

        if not os.path.isfile(temp_file):
            raise BrowserError(
                f'The browser exited without saving {output_file!r} '
                f'(exit code {result.returncode}). The page may not have '
                'loaded: chrome-headless, edge-headless and firefox-headless '
                'cannot tell whether it did. The chrome, edge and firefox '
                'browsers will give a more precise error.'
            )
        os.replace(temp_file, output_file)
    finally:
        # If the browser was stopped after it started saving the image, or
        # if the move failed, the temporary file will be removed, complete
        # or not. A file that cannot be removed will be left, so that the
        # error raised is the one of the screenshot.
        with suppress(OSError):
            os.remove(temp_file)
