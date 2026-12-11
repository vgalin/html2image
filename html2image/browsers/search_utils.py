from ..exceptions import BrowserNotFoundError

import logging
import os
import platform
import re
import shutil
import subprocess

try:
    from winreg import ConnectRegistry, OpenKey, QueryValueEx,\
            HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER, KEY_READ
except ImportError:
    # os is not Windows, and there is no need for winreg
    pass

logger = logging.getLogger(__name__)

ENV_VAR_LOOKUP_TOGGLE = 'HTML2IMAGE_TOGGLE_ENV_VAR_LOOKUP'

CHROME_EXECUTABLE_ENV_VAR_CANDIDATES = [
    'HTML2IMAGE_CHROME_BIN',
    'HTML2IMAGE_CHROME_EXE',
    'CHROME_BIN',
    'CHROME_EXE',
]

FIREFOX_EXECUTABLE_ENV_VAR_CANDIDATES = [
    'HTML2IMAGE_FIREFOX_BIN',
    'HTML2IMAGE_FIREFOX_EXE',
    'FIREFOX_BIN',
    'FIREFOX_EXE',
]


def snap_folder(executable):
    """Return a folder that the snap started by `executable` can read, or
    None if `executable` does not start a snap.

    A snap has its own /tmp, and cannot read the hidden folders of the
    home folder. On Ubuntu, /usr/bin/firefox and /usr/bin/chromium-browser
    can be scripts that start the snap.
    """
    path = shutil.which(executable) if platform.system() == 'Linux' else None
    if path is None:
        return None
    if path.startswith('/snap/bin/'):
        name = os.path.basename(path)
    else:
        try:
            with open(path, 'rb') as file:
                start = file.read(4096)
        except OSError:
            return None
        match = re.search(rb'/snap/bin/([\w.-]+)', start)
        if not start.startswith(b'#!') or not match:
            return None
        name = match.group(1).decode()
    # /snap/bin/<snap>.<command> starts a command of the snap.
    folder = os.path.join(
        os.path.expanduser('~'), 'snap', name.split('.')[0], 'common',
    )
    os.makedirs(folder, exist_ok=True)
    return folder


def get_command_origin(command):
    ''' Finds the path of a given command (windows only).

    This function is inspired by the `start` command on windows.
    It will search if the given command corresponds :
    - To an executable in the current directory
    - To an executable in the PATH environment variable
    - To an executable mentionned in the registry in the
      HKEY_LOCAL_MACHINE or HKEY_LOCAL_MACHINE hkeys in
      SOFTWARE\\[Wow6432Node\\]Microsoft\\Windows\\CurrentVersion\\App Paths\\

    It also "indirectly" validates a path to a file.

    Parameters
    ----------
    - `command`: str
        + command that will be searched.

    Returns
    -------
    - str or None
        + the path corresponding to `command`
        + None, if no path was found
    '''

    # `start "command"` itself could be used to run the command but we want to
    # assess that the command is a valid one.
    command = command.replace('start ', '')

    # which search in current directory + path
    # and file extention can be ommited
    which_result = shutil.which(command)
    if which_result:
        return which_result

    # search for command in registry

    command = command.replace('.exe', '').strip()

    # Once combined, these hkeys and keys are where the `start`
    # command seach for executable.
    hkeys = [HKEY_LOCAL_MACHINE, HKEY_CURRENT_USER]
    keys = [
        "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\"
        f"App Paths\\{command}.exe",

        "SOFTWARE\\Wow6432Node\\Microsoft\\Windows\\"
        "CurrentVersion\\App Paths\\"
        f"{command}.exe",
    ]

    for hkey in hkeys:
        with ConnectRegistry(None, hkey) as registry:
            for key in keys:
                try:
                    with OpenKey(registry, key, 0, KEY_READ) as k:
                        # if no exception: we found the exe
                        return QueryValueEx(k, '')[0]
                except Exception:
                    # cannot open key, do nothing and proceed to the next one
                    pass
    return None


def find_executable_in_env(env_var_list, browser):
    ''' Returns the executable given by the first variable of
    `env_var_list` that is set and not empty, but only if the
    `HTML2IMAGE_TOGGLE_ENV_VAR_LOOKUP` environment variable is set.
    Otherwise returns None.

    The executable can be a path or a command, such as 'chromium'.

    Parameters
    ----------
    - `env_var_list`: list[str]
        + names of the environment variables, in the order to read them
    - `browser`: str
        + name of the browser in the messages, such as 'Chrome'

    Raises
    ------
    - `BrowserNotFoundError`
        + If the variable gives neither an executable file nor a command
          found in PATH.
    '''
    if ENV_VAR_LOOKUP_TOGGLE not in os.environ:
        return None
    for env_var in env_var_list:
        path = os.environ.get(env_var)
        if path:
            if not shutil.which(path):
                raise BrowserNotFoundError(
                    f'The {env_var} environment variable gives {path!r}, '
                    'which is not an executable file or a command found '
                    'in PATH.'
                )
            logger.info(
                'Using the %s executable given by the %s environment '
                'variable: %s', browser, env_var, path,
            )
            return path
    return None


def find_chrome(user_given_executable=None):
    """ Finds a Chrome executable.

    Search Chrome on a given path. If no path given,
    try to find Chrome or Chromium-browser on a Windows or Unix system.

    Parameters
    ----------
    - `user_given_executable`: str (optional)
        + A filepath leading to a Chrome/ Chromium executable
        + Or a filename found in the current working directory
        + Or a keyword that executes Chrome/ Chromium, ex:
            - 'chromium' on linux systems
            - 'chrome' on windows (if typing `start chrome` in a cmd works)

    Raises
    ------
    - `BrowserNotFoundError`
        + If a suitable chrome executable could not be found.

    Returns
    -------
    - str
        + Path of the chrome executable on the current machine.
    """

    # try to find a chrome bin/exe in ENV
    path_from_env = find_executable_in_env(
        CHROME_EXECUTABLE_ENV_VAR_CANDIDATES, 'Chrome'
    )
    if path_from_env:
        return path_from_env

    # if an executable is given, try to use it
    if user_given_executable is not None:

        # On Windows, we cannot "safely" validate that user_given_executable
        # seems to be a chrome executable, as we cannot run it with
        # the --version flag.
        # https://bugs.chromium.org/p/chromium/issues/detail?id=158372
        #
        # We thus do the "bare minimum" and check if user_given_executable
        # is a file, a filepath, or corresponds to a keyword that can be used
        # with the start command, like so: `start user_given_executable`
        if platform.system() == 'Windows':
            command_origin = get_command_origin(user_given_executable)
            if command_origin:
                return command_origin

        # On a non-Windows OS, any executable file or command is accepted.
        # Its --version is only read to warn about an executable that does
        # not seem to be Chrome or Chromium.
        elif shutil.which(user_given_executable):
            try:
                version = subprocess.check_output(
                    [user_given_executable, '--version'], timeout=10,
                ).decode('utf-8').strip()
            except Exception:
                version = ''
            if 'chrom' not in version.lower():
                logger.warning(
                    '%r was given as the Chrome executable, but its '
                    '--version output %r does not name Chrome or Chromium. '
                    'It will still be used.', user_given_executable, version,
                )
            return user_given_executable

        # We got a user_given_executable but couldn't find it
        raise BrowserNotFoundError(
            f'{user_given_executable!r} was given as the Chrome executable, '
            'but it is not an executable file or a command found in PATH.'
        )

    # Executable not in ENV or given by the user, try to find it
    # Search for executable on a Windows OS
    if platform.system() == 'Windows':
        prefixes = [
            os.getenv('PROGRAMFILES(X86)'),
            os.getenv('PROGRAMFILES'),
            os.getenv('LOCALAPPDATA'),
        ]

        suffix = "Google\\Chrome\\Application\\chrome.exe"

        for prefix in prefixes:
            path_candidate = os.path.join(prefix, suffix)
            if os.path.isfile(path_candidate):
                return path_candidate

    # Search for executable on a Linux OS
    elif platform.system() == "Linux":

        chrome_commands = [
            'chromium',
            'chromium-browser',
            'chrome',
            'google-chrome',
            'google-chrome-stable'
        ]

        for chrome_command in chrome_commands:
            if shutil.which(chrome_command):
                # check the --version for "chrom" ?
                return chrome_command

        # snap seems to be a special case?
        # see https://stackoverflow.com/q/63375327/12182226

        try:
            version_result = subprocess.check_output(
                ["chromium-browser", "--version"]
            )
            if 'snap' in str(version_result):
                chrome_snap = (
                    '/snap/chromium/current/usr/lib/chromium-browser/chrome'
                )
                if os.path.isfile(chrome_snap):
                    return chrome_snap
        except Exception:
            pass

    # Search for executable on MacOS
    elif platform.system() == "Darwin":
        # MacOS system
        chrome_app = (
            '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
        )

        try:
            version_result = subprocess.check_output(
                [chrome_app, "--version"]
            )
            if "Google Chrome" in str(version_result):
                return chrome_app
        except Exception:
            pass

    # Couldn't find an executable (or OS not in Windows, Linux or Mac)
    raise BrowserNotFoundError(
        'Could not find a Chrome executable on this '
        'machine, please specify it yourself.'
    )

def find_firefox(user_given_executable=None):
    """ Finds a Firefox executable.

    Search Firefox on a given path. If no path given,
    try to find Firefox on a Windows or Unix system.

    Parameters
    ----------
    - `user_given_executable`: str (optional)
        + A filepath leading to a Firefox executable
        + Or a filename found in the current working directory
        + Or a keyword that executes Firefox, ex:
            - 'firefox' on linux systems
            - 'firefox' on windows (if typing `start firefox` in a cmd works)

    Raises
    ------
    - `BrowserNotFoundError`
        + If a suitable Firefox executable could not be found.

    Returns
    -------
    - str
        + Path of the Firefox executable on the current machine.
    """

    # try to find a firefox bin/exe in ENV
    path_from_env = find_executable_in_env(
        FIREFOX_EXECUTABLE_ENV_VAR_CANDIDATES, 'Firefox'
    )
    if path_from_env:
        return path_from_env

    # if an executable is given, try to use it
    if user_given_executable is not None:

        if platform.system() == 'Windows':
            user_given_executable = get_command_origin(user_given_executable)

        try:
            version_output = subprocess.check_output(
                [user_given_executable, '--version']
            ).decode('utf-8').lower()

            if 'mozilla firefox' in version_output:
                return user_given_executable
            else:
                print(
                    'Could not validate Firefox executable',
                    '(--version does not contain "Mozilla Firefox").'
                )
        except Exception:
            pass

        # We got a user_given_executable but couldn't validate it
        raise BrowserNotFoundError(
            'Failed to find a seemingly valid Firefox executable '
            'in the given path.'
        )

    # Executable not in ENV or given by the user, try to find it
    # Search for executable on a Windows OS
    if platform.system() == 'Windows':
        prefixes = [
            os.getenv('PROGRAMFILES(X86)'),
            os.getenv('PROGRAMFILES'),
            os.getenv('LOCALAPPDATA'),
        ]

        suffix = 'Mozilla Firefox\\firefox.exe'

        for prefix in prefixes:
            path_candidate = os.path.join(prefix, suffix)
            if os.path.isfile(path_candidate):
                return path_candidate

    # Search for executable on a Linux OS
    elif platform.system() == 'Linux':
        if shutil.which('firefox'):
            return 'firefox'

    # Search for executable on MacOS
    elif platform.system() == 'Darwin':
        # MacOS system

        # TODO : check if this is the right path
        firefox_app = (
            '/Applications/Firefox.app/Contents/MacOS/firefox'  # ?
        )

        try:
            version_result = subprocess.check_output(
                [firefox_app, '--version']
            )
            if 'Mozilla Firefox' in str(version_result):
                return firefox_app
        except Exception:
            pass

    # Couldn't find an executable (or OS not in Windows, Linux or Mac)
    raise BrowserNotFoundError(
        'Could not find a Firefox executable on this '
        'machine, please specify it yourself.'
    )
