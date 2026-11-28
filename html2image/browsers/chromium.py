from .browser import Browser
from ._legacy import run_screenshot, temporary_path

import os
import subprocess

class ChromiumHeadless(Browser):
    """
        Chrome/Chromium browser wrapper.

        Parameters
        ----------
        - `executable` : str, optional
            + Path to a chrome executable.
        - `flags` : list of str
            + Flags to be used by the headless browser.
            + Default flags are :
                - '--default-background-color=00000000'
                - '--hide-scrollbars'
                - '--force-device-scale-factor=1'
        - `print_command` : bool
            + Whether or not to print the command used to take a screenshot.
        - `disable_logging` : bool
            + Whether or not to disable Chrome's output.
        - `use_new_headless` : bool, optional
            + Whether or not to use the new headless mode.
            + By default, the old headless mode is used.
            + You can also keep the original behavior to backward compatibility by setting this to `None`.
    """

    def __init__(self, executable=None, flags=None, print_command=False, disable_logging=False, use_new_headless=None, allow_scripts_to_read_files=False,):
        self.executable = executable
        if not flags:
            self.flags = [
                '--default-background-color=00000000',
                '--hide-scrollbars',
                '--force-device-scale-factor=1',
            ]
        else:
            self.flags = [flags] if isinstance(flags, str) else flags

        self.print_command = print_command
        self.disable_logging = disable_logging
        self.use_new_headless = use_new_headless
        self.allow_scripts_to_read_files = allow_scripts_to_read_files

    def screenshot(
        self,
        input,
        output_path,
        output_file='screenshot.png',
        size=(1920, 1080),
    ):
        """ Calls Chrome or Chromium headless to take a screenshot.

            Parameters
            ----------
            - `output_file`: str
                + Name as which the screenshot will be saved.
                + File extension (e.g. .png) has to be included.
                + Default is screenshot.png
            - `input`: str
                + File or url that will be screenshotted.
                + Cannot be None
            - `size`: (int, int), optional
                + Two values representing the window size of the headless
                + browser and by extention, the screenshot size.
                + These two values must be greater than 0.
            Raises
            ------
            - `ValueError`
                + If the value of `size` is incorrect.
                + If `input` is empty or starts with "-".
            - `BrowserError`
                + If the browser exits without saving the screenshot.
            - `BrowserTimeoutError`
                + If the browser has not exited within the sum of
                + `start_timeout` and `page_load_timeout`
                + (`browser_start_timeout` and `page_load_timeout` in
                + `Html2Image`). The browser will then be stopped.
        """

        if not input:
            raise ValueError('The `input` parameter is empty.')

        if input.lstrip().startswith('-'):
            raise ValueError(
                f'Could not screenshot "{input}":\n'
                'An input starting with "-" would be read as a browser flag.'
            )

        if size[0] < 1 or size[1] < 1:
            raise ValueError(
                f'Could not screenshot "{output_file}" '
                f'with a size of {size}:\n'
                'A valid size consists of two integers greater than 0.'
            )

        # command used to launch chrome in
        # headless mode and take a screenshot
        headless_mode = '--headless'
        if self.use_new_headless is not None:
            headless_mode += '=new' if self.use_new_headless else '=old'

        output_file_path = os.path.join(output_path, output_file)
        temp_file_path = temporary_path(output_file_path)
        command = [
            f'{self.executable}',
            f'{headless_mode}',
            f'--screenshot={temp_file_path}',
            f'--window-size={size[0]},{size[1]}',
            *self.flags,
        ]
        if self.allow_scripts_to_read_files:
            command.append('--allow-file-access-from-files')
        command.append(f'{input}')

        if self.print_command:
            print(' '.join(command))

        run_screenshot(
            command, temp_file_path, output_file_path,
            timeout=self.start_timeout + self.page_load_timeout,
            **self._subprocess_run_kwargs,
        )
    
    @property
    def disable_logging(self):
        return self._disable_logging
    
    @disable_logging.setter
    def disable_logging(self, value):
        self._disable_logging = value

        # dict that will be passed unpacked as a parameter
        # to the subprocess.call() method to take a screenshot
        self._subprocess_run_kwargs = {
            'stdout': subprocess.DEVNULL,
            'stderr': subprocess.DEVNULL,
        } if value else {}
    
    def __enter__(self):
        print(
            'Context manager (with ... as:) is',
            f'not supported for {__class__.__name__}.'
        )

    def __exit__(self, *exc):
        pass
