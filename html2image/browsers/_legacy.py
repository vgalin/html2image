"""Runs the legacy browsers, which take one screenshot per command."""

from ..exceptions import BrowserError, BrowserTimeoutError

import os
import subprocess

# The longest wait, in seconds, for the browser to start, load the page,
# save the screenshot and exit.
SCREENSHOT_TIMEOUT = 60


def run_screenshot(command, output_file, **run_kwargs):
    """ Runs `command`, which will make the browser save `output_file`.

    An existing `output_file` will be removed first.

    Raises
    ------
    - `BrowserTimeoutError`
        + If the browser does not exit within `SCREENSHOT_TIMEOUT`
          seconds. It will then be stopped.
    - `BrowserError`
        + If the browser exits without saving `output_file`.
    """
    # An image left there by an earlier screenshot will be removed first,
    # so that it cannot be taken for the new one.
    if os.path.isfile(output_file):
        os.remove(output_file)

    try:
        result = subprocess.run(
            command, timeout=SCREENSHOT_TIMEOUT, **run_kwargs
        )
    except subprocess.TimeoutExpired:
        raise BrowserTimeoutError(
            f'The browser did not finish the screenshot {output_file!r} '
            f'within {SCREENSHOT_TIMEOUT} seconds and was stopped. The page '
            'may be too slow to load, or may never answer.'
        ) from None

    if not os.path.isfile(output_file):
        raise BrowserError(
            f'The browser exited without saving {output_file!r} '
            f'(exit code {result.returncode}). The page may not have '
            'loaded: chrome-headless, edge-headless and firefox-headless '
            'cannot tell whether it did. The chrome, edge and firefox '
            'browsers will give a more precise error.'
        )
