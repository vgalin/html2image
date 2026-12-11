from .chromium import ChromiumHeadless
from .search_utils import find_chrome


class ChromeHeadless(ChromiumHeadless):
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
            + You can also keep the original behavior for backward
              compatibility by setting this to `None`.
    """

    def __init__(
        self,
        executable=None,
        flags=None,
        print_command=False,
        disable_logging=False,
        use_new_headless=None,
        allow_scripts_to_read_files=False,
    ):
        super().__init__(
            executable=executable,
            flags=flags,
            print_command=print_command,
            disable_logging=disable_logging,
            use_new_headless=use_new_headless,
            allow_scripts_to_read_files=allow_scripts_to_read_files,
        )

    @property
    def executable(self):
        return self._executable

    @executable.setter
    def executable(self, value):
        self._executable = find_chrome(value)
