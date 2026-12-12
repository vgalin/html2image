from .browser import (
    CONNECTION_ERRORS,
    CONNECTION_LOST,
    PAGE_LOAD_TIMEOUT_HINT,
    START_TIMEOUT_HINT,
    BiDiBrowser,
    ConcurrentBrowser,
    read_message,
    remove_profile,
)
from ._page_fit_common import DEFAULT_MAX_PIXELS
from .search_utils import find_firefox, snap_folder
from . import _firefox_page_fit, _selector
from ..exceptions import (
    BrowserError,
    BrowserTimeoutError,
    PageLoadError,
    PageLoadTimeoutError,
)

import base64
import copy
import json
import logging
import os
from pathlib import Path
import queue
import socket
import subprocess
import tempfile
import threading
import time
from urllib.parse import urldefrag, urlparse

from websocket import (
    WebSocketConnectionClosedException,
    WebSocketTimeoutException,
    create_connection,
)

logger = logging.getLogger(__name__)

BIDI_TIMEOUT = 30

# A Firefox that starts well answers session.new in less than a second, see
# `_connect_ws()`.
SESSION_TIMEOUT = 10

DOWNLOAD_EVENT = 'browsingContext.downloadWillBegin'

CM_PER_INCH = 2.54

# Firefox refuses to capture an area larger than this number of pixels, in
# width or in height.
MAX_CAPTURE_SIZE = 65535


class _SharedConnection:
    """The connection to Firefox of the windows of `max_concurrency`.

    Firefox refuses a second connection to its session, so the windows
    share this one. A thread will read every message, and pass each answer
    to the window that sent the command, and each event to the window of
    its browsing context. Each window will read its messages from its own
    `_Channel`, as from a connection of its own.
    """

    def __init__(self, ws):
        self._ws = ws
        # Held while a command is numbered and sent, and while the channels
        # are added, removed or given a message.
        self._lock = threading.Lock()
        self._message_id = 0
        # The channel that waits for each answer, by message ID.
        self._waiting = {}
        self._channels = []
        self._closed = False
        ws.settimeout(None)
        threading.Thread(target=self._read, daemon=True).start()

    def channel(self, context_id=None):
        """Return a new channel, which will receive the answers to its
        commands and the events of the browsing context `context_id`."""
        channel = _Channel(self, context_id)
        with self._lock:
            if self._closed:
                channel.messages.put(None)
            else:
                self._channels.append(channel)
        return channel

    def remove(self, channel):
        with self._lock:
            if channel in self._channels:
                self._channels.remove(channel)

    def send(self, channel, method, params):
        """Send a command for `channel`, and return its ID."""
        with self._lock:
            if self._closed:
                raise BrowserError(CONNECTION_LOST)
            self._message_id += 1
            self._waiting[self._message_id] = channel
            payload = {
                'id': self._message_id,
                'method': method,
                'params': params,
            }
            try:
                self._ws.send(json.dumps(payload))
            except CONNECTION_ERRORS as error:
                raise BrowserError(CONNECTION_LOST) from error
            return self._message_id

    def _read(self):
        """Pass each message to its channel, until the connection is lost
        or closed. Each channel will then raise `BrowserError`."""
        try:
            while True:
                raw = self._ws.recv()
                message = read_message(raw)
                with self._lock:
                    if 'id' in message:
                        channels = [self._waiting.pop(message['id'], None)]
                    else:
                        context_id = message.get('params', {}).get('context')
                        channels = [
                            channel for channel in self._channels
                            if channel.context_id == context_id
                        ]
                    for channel in channels:
                        if channel is not None:
                            channel.messages.put(raw)
        except Exception:
            logger.debug('Stopped reading from Firefox.', exc_info=True)
        finally:
            with self._lock:
                self._closed = True
                for channel in self._channels:
                    channel.messages.put(None)
                self._channels = []

    def close(self):
        # The thread that reads is woken up first. The close() of the
        # connection would wait for it, forever if Firefox stopped
        # answering.
        try:
            self._ws.abort()
        except OSError:
            # With websocket-client 1.9.0 and older, abort() fails when that
            # thread is closing the socket itself, after Firefox stopped
            # abruptly. The socket is then already closed, and that thread
            # no longer waits.
            pass
        self._ws.shutdown()


class _Channel:
    """The messages of one window, read as from a WebSocket connection, see
    `_SharedConnection`."""

    def __init__(self, connection, context_id):
        self._connection = connection
        self.context_id = context_id
        # The messages as Firefox sent them, and None once the connection
        # is lost or the channel is closed.
        self.messages = queue.Queue()
        self._timeout = None

    def send(self, method, params):
        return self._connection.send(self, method, params)

    def settimeout(self, timeout):
        self._timeout = timeout

    def recv(self):
        try:
            raw = self.messages.get(timeout=self._timeout)
        except queue.Empty:
            raise WebSocketTimeoutException('Timed out.') from None
        if raw is None:
            # Left for the next calls, which will fail as well.
            self.messages.put(None)
            raise WebSocketConnectionClosedException(CONNECTION_LOST)
        return raw

    def close(self):
        self._connection.remove(self)
        self.messages.put(None)


class FirefoxBiDi(BiDiBrowser, ConcurrentBrowser):
    """Firefox backend using the WebDriver BiDi protocol.

    Connects directly to Firefox's BiDi WebSocket endpoint
    (ws://127.0.0.1:<port>/session) without requiring geckodriver.

    Known limitations:
    - Transparent PNG backgrounds for standalone SVG files may render as
      opaque white instead of transparent. This is a BiDi protocol limitation.
    """

    def __init__(
        self,
        executable=None,
        flags=None,
        print_command=False,
        bidi_port=None,
        disable_logging=False,
        allow_scripts_to_read_files=False,
        max_concurrency=1,
        isolate_pages=True,
    ):
        self._init_windows(max_concurrency, isolate_pages)
        self.executable = executable
        if not flags:
            self.flags = []
        else:
            self.flags = [flags] if isinstance(flags, str) else list(flags)

        self.print_command = print_command
        self._bidi_port = bidi_port
        self._disable_logging = disable_logging
        self.allow_scripts_to_read_files = allow_scripts_to_read_files

        self.proc = None
        self._ws = None
        # With more than one window, the connection that they share.
        self._connection = None
        self._session_id = None
        self._context_id = None
        # Private context of the page, which Firefox calls a user context,
        # see `_open_private_page()`.
        self._user_context = None
        self._profile_dir = None
        self._current_port = None
        self._downloads_reported = False
        self._message_id = 0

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

    @staticmethod
    def _normalize_input(input_value):
        if os.path.exists(input_value):
            return Path(input_value).resolve().as_uri()
        parsed = urlparse(input_value)
        if parsed.scheme:
            return input_value
        return input_value

    def _pick_port(self):
        if self._bidi_port is not None:
            return self._bidi_port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            return int(sock.getsockname()[1])

    def _write_profile_prefs(self, profile_dir):
        Path(profile_dir).mkdir(parents=True, exist_ok=True)
        # When security.fileuri.strict_origin_policy is true (Firefox's
        # default), a file:// page cannot read other local files. Firefox
        # sets it to false when it is controlled remotely, as here (see
        # RecommendedPreferences.sys.mjs in Firefox's source). A value in
        # user.js overrides that, so we set it back to true unless
        # allow_scripts_to_read_files is enabled.
        strict_origin = 'false' if self.allow_scripts_to_read_files else 'true'
        # By default, Firefox would save the files that a URL downloads in the
        # user's Downloads folder. They are saved in the profile instead, which
        # is deleted once Firefox is closed.
        download_dir = json.dumps(os.path.join(profile_dir, 'downloads'))
        # By default, Firefox asks Windows to start it again if Windows
        # restarts for an update while it runs. It would then start without
        # --headless, in a visible window, with this profile created again
        # empty.
        # The private contexts of Firefox share its history, so a link to a
        # page captured before could have been drawn as visited. Without
        # history, no link will be drawn as visited.
        prefs = [
            '// File generated by html2image',
            'user_pref("devtools.chrome.enabled", true);',
            'user_pref("devtools.debugger.prompt-connection", false);',
            'user_pref("devtools.debugger.remote-enabled", true);',
            'user_pref("remote.active-protocols", 3);',
            'user_pref("fission.bfcacheInParent", false);',
            'user_pref("fission.webContentIsolationStrategy", 0);',
            f'user_pref("security.fileuri.strict_origin_policy", {strict_origin});',
            'user_pref("browser.download.folderList", 2);',
            f'user_pref("browser.download.dir", {download_dir});',
            'user_pref("toolkit.winRegisterApplicationRestart", false);',
            'user_pref("places.history.enabled", false);',
        ]
        if self.max_concurrency > 1:
            # Firefox loads the pages from files in a single process by
            # default. With several windows, a page from a file that never
            # finished loading then blocked the pages from files of the
            # other windows.
            prefs.append(
                'user_pref("dom.ipc.processCount.file", '
                f'{self.max_concurrency});'
            )
        Path(profile_dir, 'user.js').write_text(
            '\n'.join(prefs) + '\n', encoding='utf-8'
        )

    def _start_firefox(self):
        if self.proc is not None and self.proc.poll() is None:
            return

        self._profile_dir = tempfile.mkdtemp(
            prefix='html2image_firefox_bidi_',
            dir=snap_folder(self.executable),
        )
        self._write_profile_prefs(self._profile_dir)
        self._current_port = self._pick_port()

        command = [
            str(self.executable),
            '--headless',
            '-no-remote',
            '--new-instance',
            '--profile', self._profile_dir,
            f'--remote-debugging-port={self._current_port}',
            *self.flags,
            'about:blank',
        ]

        if self.print_command:
            print(' '.join(command))

        if not self.disable_logging:
            logger.info(
                'Starting headless Firefox with --remote-debugging-port=%s.',
                self._current_port,
            )

        popen_kwargs = {}
        if self.disable_logging:
            popen_kwargs['stdout'] = subprocess.DEVNULL
            popen_kwargs['stderr'] = subprocess.DEVNULL

        creationflags = 0
        if os.name == 'nt':
            creationflags = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
            creationflags |= getattr(subprocess, 'CREATE_NO_WINDOW', 0)

        self.proc = subprocess.Popen(
            command,
            creationflags=creationflags,
            **popen_kwargs,
        )

    def _bidi_send(self, method, **params):
        if isinstance(self._ws, _Channel):
            # The commands of the windows are numbered by the connection
            # that they share.
            return self._ws.send(method, params)
        self._message_id += 1
        payload = {
            'id': self._message_id,
            'method': method,
            'params': params,
        }
        try:
            self._ws.send(json.dumps(payload))
        except CONNECTION_ERRORS as error:
            raise BrowserError(CONNECTION_LOST) from error
        return self._message_id

    def _bidi_recv_until(self, predicate, timeout=BIDI_TIMEOUT):
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.1, deadline - time.time())
            self._ws.settimeout(remaining)
            try:
                raw = self._ws.recv()
            except WebSocketTimeoutException as exc:
                raise BrowserTimeoutError(
                    f'Timed out after {timeout}s waiting for BiDi message'
                ) from exc
            except CONNECTION_ERRORS as error:
                raise BrowserError(CONNECTION_LOST) from error
            message = read_message(raw)
            matched = predicate(message)
            if matched:
                return matched
        raise BrowserTimeoutError(
            f'Timed out after {timeout}s waiting for matching BiDi message'
        )

    def _bidi_expect_ok(self, message_id, timeout=BIDI_TIMEOUT):
        message = self._bidi_recv_until(
            lambda m: m if m.get('id') == message_id else None,
            timeout=timeout,
        )
        if message.get('type') == 'error' or 'error' in message:
            raise BrowserError(f'BiDi error for id={message_id}: {message}')
        return message

    def _start_expect_ok(self, message_id, timeout=None):
        """Wait for the answer to a command sent while Firefox starts, see
        `_bidi_expect_ok()`.

        Wait at most `timeout` seconds, by default `start_timeout` seconds.
        After the default wait, the error will tell how to wait longer.
        """
        if timeout is not None:
            return self._bidi_expect_ok(message_id, timeout=timeout)
        try:
            return self._bidi_expect_ok(message_id, timeout=self.start_timeout)
        except BrowserTimeoutError as error:
            raise BrowserTimeoutError(
                'Firefox did not finish starting within '
                f'{self.start_timeout:g} seconds. {START_TIMEOUT_HINT}'
            ) from error

    def _connect_ws(self):
        """Start Firefox, connect to its BiDi WebSocket and open a session.

        Firefox answers session.new once its first window has started.
        Sometimes that window never finishes starting, and Firefox never
        answers. If Firefox does not give the session within
        `SESSION_TIMEOUT` seconds, or `start_timeout` seconds if that is
        less, it will be closed and started once more, with
        `start_timeout` seconds to answer.
        """
        try:
            self._start_session(min(SESSION_TIMEOUT, self.start_timeout))
        except BrowserTimeoutError:
            if self._ws is None or self._session_id is not None:
                # Firefox did not accept the connection in time, or it gave
                # its session and is only slow. Another start would take as
                # long.
                raise
            logger.debug(
                'Firefox did not finish starting. Starting it again.',
                exc_info=True,
            )
            self.__exit__()
            self._start_session()

    def _start_session(self, timeout=None):
        """Start Firefox, connect to its BiDi WebSocket and open a session,
        waiting at most `timeout` seconds for the session, by default
        `start_timeout` seconds, see `_connect_ws()`.

        The connection will be retried while Firefox starts, but not the
        session: Firefox keeps a session when its connection closes, and
        would refuse any new one.
        """
        self._start_firefox()

        ws_url = f'ws://127.0.0.1:{self._current_port}/session'
        deadline = time.monotonic() + self.start_timeout
        retry_delay = 0.5

        while True:
            try:
                # Firefox refuses a connection that sends an Origin header,
                # unless it was started with --remote-allow-origins.
                self._ws = create_connection(
                    ws_url, timeout=10, suppress_origin=True
                )
                break
            except CONNECTION_ERRORS as error:
                if self.proc.poll() is not None:
                    raise BrowserError(
                        f'Firefox exited with code {self.proc.returncode} '
                        'before accepting the connection.'
                    ) from error
                if time.monotonic() >= deadline:
                    raise BrowserTimeoutError(
                        'Could not connect to Firefox on port '
                        f'{self._current_port} within '
                        f'{self.start_timeout:g} seconds. {START_TIMEOUT_HINT}'
                    ) from error
                logger.debug(
                    'BiDi connection attempt failed: %s. Retrying in %.1fs...',
                    error, retry_delay,
                )
                time.sleep(retry_delay)

        logger.debug('Connected to Firefox BiDi WebSocket.')
        self._new_session(timeout)

    def _new_session(self, timeout=None):
        status_id = self._bidi_send('session.status')
        self._start_expect_ok(status_id, timeout)

        session_response = self._start_expect_ok(
            self._bidi_send('session.new', capabilities={'alwaysMatch': {}}),
            timeout,
        )
        self._session_id = session_response['result']['sessionId']

        # Firefox 144 and later report when a URL starts a download, see
        # `_navigate()`. Older versions answer that this event is not valid.
        subscribe_id = self._bidi_send(
            'session.subscribe',
            events=[DOWNLOAD_EVENT],
        )
        try:
            response = self._bidi_recv_until(
                lambda m: m if m.get('id') == subscribe_id else None,
                timeout=min(10, self.start_timeout),
            )
        except BrowserTimeoutError:
            # Firefox may only be slow, and is taken for one that reports
            # downloads. If it does not report them, this will only cost one
            # more command to Firefox per page.
            logger.debug('Firefox did not answer session.subscribe in time.')
            self._downloads_reported = True
        else:
            self._downloads_reported = 'error' not in response
            if not self._downloads_reported:
                logger.debug(
                    'Firefox refused to report downloads: %s: %s',
                    response['error'], response.get('message'),
                )

        response = self._start_expect_ok(
            self._bidi_send('browsingContext.getTree')
        )
        contexts = response['result'].get('contexts')
        if contexts:
            self._context_id = str(contexts[0]['context'])
        else:
            self._context_id = self._create_context(starting=True)

    def _get_tree(self, **options):
        response = self._bidi_expect_ok(
            self._bidi_send('browsingContext.getTree', **options)
        )
        return list(response['result'].get('contexts', []))

    def _create_context(self, kind='tab', starting=False, **options):
        """Open a tab or a window, and return its browsing context.

        With `starting`, which is True while Firefox starts, the wait will
        follow `start_timeout`, see `_start_expect_ok()`.
        """
        message_id = self._bidi_send(
            'browsingContext.create', type=kind, **options
        )
        if starting:
            response = self._start_expect_ok(message_id)
        else:
            response = self._bidi_expect_ok(message_id, timeout=20)
        return str(response['result']['context'])

    def _open_window(self, new_window=True, starting=False):
        """Return a copy of this object, which will capture pages in a
        window of its own, through the shared connection.

        Without `new_window`, the window is the page that Firefox opened.
        A copy only captures pages, it never starts or stops Firefox, and
        never uses its locks. `starting` is passed to `_create_context()`.
        """
        window = copy.copy(self)
        window._windows = None
        window._ws = self._connection.channel()
        if new_window:
            # A tab that is not in front would draw its page more slowly.
            window._context_id = window._create_context(
                'window', starting=starting
            )
        window._ws.context_id = window._context_id
        # The window, whichever tab it takes a screenshot in.
        window._window_context_id = window._context_id
        return window

    def _close_window(self, window):
        """Close the window of `window`, and the private context of its
        screenshot, see `_replace_window()`.

        Return False if Firefox did not answer.
        """
        commands = [
            ('browsingContext.close', {'context': window._window_context_id})
        ]
        if window._user_context:
            # Its tabs will be closed with it.
            commands.append(('browser.removeUserContext',
                             {'userContext': window._user_context}))
        try:
            for method, params in commands:
                message_id = self._bidi_send(method, **params)
                self._bidi_recv_until(
                    lambda message: message.get('id') == message_id,
                    timeout=2,
                )
        except BrowserError:
            return False
        return True

    def _open_private_page(self, new_window=False, blank_start_page=False):
        """Open a tab in a new private context, which has its own cookies,
        storage and cache, see `ConcurrentBrowser._page()`.

        With `new_window`, the tab will be in a new window. With
        `blank_start_page`, the tab used before, which Firefox opened when
        it started, will then be left blank, and not closed: once the
        private context is removed, Firefox would have no window left to
        open the next tab in. Return False if this version of Firefox cannot
        open a private context, which is the case before version 124.
        """
        start_page = self._context_id
        message_id = self._bidi_send('browser.createUserContext')
        response = self._bidi_recv_until(
            lambda message: message if message.get('id') == message_id
            else None
        )
        if response.get('error') == 'unknown command':
            return False
        if 'error' in response:
            raise BrowserError(f'BiDi error for id={message_id}: {response}')
        self._user_context = response['result']['userContext']
        self._context_id = self._create_context(
            'window' if new_window else 'tab', userContext=self._user_context
        )
        if isinstance(self._ws, _Channel):
            # The events of the new tab will reach this window.
            self._ws.context_id = self._context_id
        if blank_start_page:
            self._bidi_expect_ok(self._bidi_send(
                'browsingContext.navigate', context=start_page,
                url='about:blank', wait='complete',
            ))
        return True

    def _close_page(self):
        """Close the tab, with its private context, see
        `ConcurrentBrowser._page()`."""
        user_context, self._user_context = self._user_context, None
        self._context_id = None
        # Its tabs will be closed with it.
        self._bidi_expect_ok(self._bidi_send(
            'browser.removeUserContext', userContext=user_context
        ))

    def _leave_page(self):
        """Close the windows that the page opened, see
        `ConcurrentBrowser._page()`.

        With `isolate_pages=False`, they would otherwise stay open, and keep
        running, until Firefox is closed. The windows opened by its frames,
        or by these windows, will be closed too, but not the other windows
        of `max_concurrency`. The page itself will keep running until the next
        page is loaded in its tab: leaving it blank would cost almost as
        much as a private page.
        """
        contexts = self._get_tree()

        def ids(context):
            """The ID of `context`, and those of its frames."""
            yield context['context']
            for child in context.get('children') or []:
                yield from ids(child)

        # The tab, the windows opened from it, the windows opened from these
        # windows, and so on, with their frames.
        family = set()
        added = True
        while added:
            added = False
            for context in contexts:
                if context['context'] not in family and (
                    context['context'] == self._context_id
                    or context.get('originalOpener') in family
                ):
                    family.update(ids(context))
                    added = True
        for context in contexts:
            if context['context'] in family - {self._context_id}:
                self._bidi_expect_ok(self._bidi_send(
                    'browsingContext.close', context=context['context']
                ))

    def _set_viewport(self, width, height):
        self._bidi_expect_ok(
            self._bidi_send(
                'browsingContext.setViewport',
                context=self._context_id,
                viewport={'width': width, 'height': height},
                devicePixelRatio=1,
            ),
            timeout=20,
        )

    def _navigate(self, url):
        """Load `url` in the page.

        An error answer from Firefox means that the page could not be
        loaded, as with Chrome. A URL that starts a download is not an error
        for Firefox: the tab keeps its previous page, and the answer gives
        the URL of that page, about:blank in a new tab. Both cases will
        raise `PageLoadError`, except a download that Firefox does not
        report in time, in a tab that already showed a page other than
        about:blank.

        Another anchor of the page that the tab shows is reached without
        loading the page again. The page will then be loaded again, so that
        the screenshot will show it as it is now, as in a new tab.
        """
        # The page that the tab shows, if `url` may be one of its anchors.
        shown = (
            self._get_tree(root=self._context_id, maxDepth=0)[0]['url']
            if '#' in url else None
        )
        # The contexts in which a download started. The navigation ID that
        # Firefox gives with a download does not always match its answer.
        downloads = []

        def answer_to(message_id):
            def is_answer(message):
                if message.get('method') == DOWNLOAD_EVENT:
                    downloads.append(message['params']['context'])
                return message if message.get('id') == message_id else None
            return is_answer

        def load(method, **params):
            message_id = self._bidi_send(
                method, context=self._context_id, wait='complete', **params
            )
            try:
                message = self._bidi_recv_until(
                    answer_to(message_id), timeout=self.page_load_timeout
                )
            except BrowserTimeoutError as error:
                raise PageLoadTimeoutError(
                    'The page did not finish loading within '
                    f'{self.page_load_timeout:g} seconds. '
                    f'{PAGE_LOAD_TIMEOUT_HINT}'
                ) from error
            if message.get('type') == 'error' or 'error' in message:
                raise PageLoadError(
                    f'BiDi error for id={message_id}: {message}'
                )
            return message['result']

        result = load('browsingContext.navigate', url=url)
        if shown and urldefrag(shown).url == urldefrag(result['url']).url:
            load('browsingContext.reload')

        if self._downloads_reported:
            # Firefox can report the download just after its answer to the
            # navigation, so it is left the time to answer one more command.
            self._bidi_recv_until(answer_to(self._bidi_send('session.status')))
        if self._context_id in downloads:
            raise PageLoadError(
                'Navigation failed: the URL started a download instead of '
                'loading a page.'
            )
        if url != 'about:blank' and result['url'] == 'about:blank':
            # The tab still shows about:blank, although another URL was asked.
            # The download event can arrive even after the answer to
            # session.status, and Firefox 143 and older do not send it.
            raise PageLoadError(
                'Navigation failed: the URL did not load a page. It may have '
                'started a download instead.'
            )

    def _evaluate(self, expression):
        """Return the value of a JavaScript expression that returns JSON."""
        response = self._bidi_expect_ok(
            self._bidi_send(
                'script.evaluate',
                expression=expression,
                target={'context': self._context_id},
                awaitPromise=True,
            ),
        )
        result = response['result']
        if result['type'] == 'exception':
            raise BrowserError(
                f'JavaScript error: {result["exceptionDetails"]["text"]}'
            )
        return json.loads(result['result']['value'])

    def _capture(self, output_file_path, origin='viewport', clip=None):
        """Save an image of the viewport, or of the `clip` area.

        The coordinates of `clip` are relative to `origin`, 'viewport' or
        'document'.
        """
        ext = os.path.splitext(output_file_path)[1].lower()
        format_type = 'image/jpeg' if ext in ('.jpg', '.jpeg') else 'image/png'
        area = {'clip': {'type': 'box', **clip}} if clip else {}

        response = self._bidi_expect_ok(
            self._bidi_send(
                'browsingContext.captureScreenshot',
                context=self._context_id,
                origin=origin,
                format={'type': format_type},
                **area,
            ),
            timeout=30,
        )
        Path(output_file_path).write_bytes(base64.b64decode(response['result']['data']))

    def _capture_from_viewport(self, output_file_path, box, clip):
        """Save an image of `clip`, scrolling the page to show it if needed.

        The page is left scrolled. Returns False, without saving anything, if
        `clip` does not fit in the viewport.
        """
        scroll = _selector.viewport_scroll(box, clip)
        if scroll is None:
            return False

        scroll_x, scroll_y = self._evaluate(_selector.scroll_js(*scroll))
        self._capture(
            output_file_path,
            'viewport',
            {**clip, 'x': clip['x'] - scroll_x, 'y': clip['y'] - scroll_y},
        )
        return True

    def _capture_elements(self, output_path, elements, padding):
        """Save an image of each element, see `screenshot()`."""
        _selector.check_selectors(
            self._evaluate, [selector for selector, _ in elements]
        )

        missing, too_large = [], []
        for element in elements:
            selector, output_file = element
            output_file_path = os.path.join(output_path, output_file)
            # The page is scrolled back as loaded after each element, so
            # that each image is the same as with one call per selector.
            box = self._evaluate(_selector.element_box_js(selector))
            clip = _selector.element_clip(box, padding)
            if clip is None:
                missing.append(element)
            elif max(clip['width'], clip['height']) > MAX_CAPTURE_SIZE:
                too_large.append(element)
            # Firefox only captures from the document what is inside of the
            # root element. On a page without doctype, the root element can
            # be much smaller than the page: the element is then captured
            # from the viewport.
            elif (
                clip['x'] + clip['width'] <= box['rootWidth']
                and clip['y'] + clip['height'] <= box['rootHeight']
            ):
                self._capture(output_file_path, 'document', clip)
            elif not self._capture_from_viewport(output_file_path, box, clip):
                too_large.append(element)
            if box is not None:
                self._evaluate(_selector.restore_js(selector, box))
        return missing, too_large

    def _print(self, output_file_path, options):
        # BiDi lengths are in centimeters.
        top, right, bottom, left = (
            length * CM_PER_INCH for length in options['margin']
        )
        response = self._bidi_expect_ok(
            self._bidi_send(
                'browsingContext.print',
                context=self._context_id,
                page={
                    'width': options['width'] * CM_PER_INCH,
                    'height': options['height'] * CM_PER_INCH,
                },
                margin={
                    'top': top, 'right': right, 'bottom': bottom, 'left': left,
                },
                background=options['background'],
                scale=options['scale'],
                # Firefox ignores the scale while it shrinks wide pages
                # to fit the paper.
                shrinkToFit=options['scale'] == 1,
            ),
            timeout=30,
        )
        Path(output_file_path).write_bytes(base64.b64decode(response['result']['data']))

    def _shutdown_process_tree(self):
        if self.proc is None or self.proc.poll() is not None:
            return

        if os.name == 'nt':
            subprocess.run(
                ['taskkill', '/PID', str(self.proc.pid), '/T'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            try:
                self.proc.wait(timeout=5)
                return
            except subprocess.TimeoutExpired:
                pass
            subprocess.run(
                ['taskkill', '/PID', str(self.proc.pid), '/T', '/F'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        else:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

    def screenshot(
        self,
        input,
        output_path,
        output_file='screenshot.png',
        size=(1920, 1080),
        pdf_options=None,
        elements=None,
        selector_padding=0,
        full_page=False,
        full_page_stability_timeout=None,
        full_page_profile='balanced',
        full_page_fixed_elements='auto',
        full_page_max_pixels=DEFAULT_MAX_PIXELS,
    ):
        """Take a screenshot using Firefox via WebDriver BiDi.

        If `pdf_options` is given, the page is printed to a PDF instead.

        If `elements` is given, an image of each element is saved instead,
        as with `ChromeCDP.screenshot()`.

        If `full_page` is True, an image of the whole page will be saved
        instead, see `_firefox_page_fit.capture_full_page()`.
        """
        target_url = self._normalize_input(input)
        with self._window() as window:
            width, height = size if size else (1920, 1080)

            window._set_viewport(width, height)
            window._navigate(target_url)
            if pdf_options is not None:
                window._print(
                    os.path.join(output_path, output_file), pdf_options
                )
            elif elements is not None:
                return window._capture_elements(
                    output_path, elements, selector_padding
                )
            elif full_page:
                _firefox_page_fit.capture_full_page(
                    window,
                    output_path,
                    output_file,
                    width,
                    height,
                    stability_timeout=full_page_stability_timeout,
                    profile=full_page_profile,
                    fixed_elements=full_page_fixed_elements,
                    max_pixels=full_page_max_pixels,
                )
            else:
                window._capture(os.path.join(output_path, output_file))

    def __enter__(self):
        """Start Firefox and establish a BiDi session."""
        with self._lock:
            try:
                self._connect_ws()
                if self.max_concurrency > 1:
                    self._connection = _SharedConnection(self._ws)
                    self._ws = self._connection.channel()
                    # The first window is the page that Firefox opened.
                    self._windows = [
                        self._open_window(new_window=index > 0, starting=True)
                        for index in range(self.max_concurrency)
                    ]
                return self
            except Exception:
                self.__exit__()
                raise

    def __exit__(self, *exc):
        """Close the BiDi session and shut down Firefox."""
        with self._lock:
            # The windows in use will be closed with Firefox, and their
            # captures will fail.
            for window in self._windows or []:
                window._ws.close()
            self._windows = None
            self._stop_firefox()

    def _stop_firefox(self):
        """Close Firefox and delete its profile, see `__exit__()`."""
        if not self.disable_logging:
            logger.info(
                'Closing Firefox BiDi instance on port %s.',
                self._current_port,
            )

        if self._ws:
            # browser.close also ends the session. Firefox closes the
            # connection once it has answered, then exits. If Firefox
            # refuses the command, or does not exit in time, it is stopped
            # below.
            try:
                close_id = self._bidi_send('browser.close')
                self._bidi_expect_ok(close_id, timeout=10)
                self.proc.wait(timeout=5)
            except Exception:
                logger.debug('Firefox did not close by itself.', exc_info=True)
            try:
                self._ws.close()
            except Exception:
                pass
            finally:
                self._ws = None
                self._session_id = None
                self._context_id = None
                self._user_context = None
                self._start_page_used = False

        if self._connection:
            # Its thread will stop reading.
            self._connection.close()
            self._connection = None

        self._shutdown_process_tree()
        self.proc = None

        if self._profile_dir:
            remove_profile(self._profile_dir)
            self._profile_dir = None
