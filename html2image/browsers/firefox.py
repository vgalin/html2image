from .browser import Browser, remove_profile
from ._legacy import run_screenshot, temporary_path
from .search_utils import find_firefox, snap_folder

import logging
import os
from pathlib import Path
import subprocess
import tempfile

logger = logging.getLogger(__name__)


class FirefoxHeadlessScreenshot(Browser):
    """Firefox CLI screenshot backend using the --screenshot flag.

    Known limitations:
    - JPEG output is not natively supported; .jpg/.jpeg extensions still
      produce PNG-encoded files on most Firefox versions.
    - Transparent PNG backgrounds for standalone SVG files may not render
      correctly.
    """

    def __init__(
        self,
        executable=None,
        flags=None,
        print_command=False,
        disable_logging=False,
        allow_scripts_to_read_files=False,
    ):
        self.executable = executable
        if not flags:
            self.flags = []
        else:
            self.flags = [flags] if isinstance(flags, str) else list(flags)

        self.print_command = print_command
        self._disable_logging = disable_logging
        self.allow_scripts_to_read_files = allow_scripts_to_read_files

    @property
    def executable(self):
        return self._executable

    @executable.setter
    def executable(self, value):
        self._executable = find_firefox(value)

    @property
    def disable_logging(self):
        return self._disable_logging

    @disable_logging.setter
    def disable_logging(self, value):
        self._disable_logging = value

    def screenshot(
        self,
        input,
        output_path,
        output_file='screenshot.png',
        size=(1920, 1080),
    ):
        """Take a screenshot using Firefox's --screenshot CLI flag.

        Raises
        ------
        - `ValueError`
            + If `input` starts with "-", or if `output_file` ends with
            + .jpg or .jpeg.
        - `BrowserError`
            + If the browser exits without saving the screenshot.
        - `BrowserTimeoutError`
            + If the browser has not exited within the sum of
            + `start_timeout` and `page_load_timeout`
            + (`browser_start_timeout` and `page_load_timeout` in
            + `Html2Image`). The browser will then be stopped.
        """
        width, height = size if size else (1920, 1080)

        if input.lstrip().startswith('-'):
            raise ValueError(
                f'Could not screenshot "{input}":\n'
                'An input starting with "-" would be read as a browser flag.'
            )

        ext = os.path.splitext(output_file)[1].lower()
        if ext in ('.jpg', '.jpeg'):
            raise ValueError(
                "firefox-headless does not support JPEG output: "
                "Firefox --screenshot always produces PNG. "
                "Use a .png extension, or switch to browser='firefox' "
                "for JPEG support."
            )

        if os.path.exists(input):
            target_url = Path(input).resolve().as_uri()
        else:
            target_url = input

        profile_dir = tempfile.mkdtemp(
            prefix='html2image_firefox_cli_', dir=snap_folder(self.executable),
        )
        try:
            strict_origin = 'false' if self.allow_scripts_to_read_files else 'true'
            # Firefox will not ask Windows to start it again after a restart
            # for an update, see `FirefoxBiDi._write_profile_prefs()`.
            Path(profile_dir, 'user.js').write_text(
                f'user_pref("security.fileuri.strict_origin_policy", {strict_origin});\n'
                'user_pref("toolkit.winRegisterApplicationRestart", false);\n',
                encoding='utf-8',
            )
            output_full_path = os.path.join(output_path, output_file)
            temp_full_path = temporary_path(output_full_path)
            command = [
                str(self.executable),
                '--headless',
                '-no-remote',
                '--new-instance',
                '--profile', profile_dir,
                f'--window-size={width},{height}',
                f'--screenshot={temp_full_path}',
                target_url,
                *self.flags,
            ]

            if self.print_command:
                print(' '.join(command))

            if not self.disable_logging:
                logger.info('Running Firefox CLI screenshot.')

            popen_kwargs = {}
            if self.disable_logging:
                popen_kwargs['stdout'] = subprocess.DEVNULL
                popen_kwargs['stderr'] = subprocess.DEVNULL

            run_screenshot(
                command, temp_full_path, output_full_path,
                timeout=self.start_timeout + self.page_load_timeout,
                **popen_kwargs,
            )
        finally:
            remove_profile(profile_dir)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass
