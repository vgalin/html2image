"""Issue #75: Google Chrome, not run as root, with /tmp/chrome unwritable.

    python essai_75.py <label>

Takes a screenshot with Google Chrome, and notes the command lines of
chrome_crashpad_handler, which writes the crash reports (temporary).
"""
import inspect
import os
import subprocess
import sys
import threading
import time

from essai_snap import OUT, PAGE_HTML, check_image

from html2image import Html2Image


def watch_crashpad(lines, stop):
    while not stop.is_set():
        ps = subprocess.run(
            ['ps', '-eo', 'args'], capture_output=True, text=True,
        )
        lines.update(
            line for line in ps.stdout.splitlines() if 'crashpad' in line
        )
        time.sleep(0.1)


def main(label):
    output = OUT / 'c75'
    kwargs = {
        'browser': 'chrome',
        'browser_executable': '/usr/bin/google-chrome',
        'output_path': str(output),
        'size': (800, 600),
    }
    parameters = inspect.signature(Html2Image.__init__).parameters
    develop = 'browser_start_timeout' in parameters
    if develop:
        kwargs['browser_start_timeout'] = 30
    print('uid:', os.getuid(), flush=True)
    hti = Html2Image(**kwargs)
    print('browser:', type(hti.browser).__name__, hti.browser.executable)

    lines, stop = set(), threading.Event()
    watcher = threading.Thread(target=watch_crashpad, args=(lines, stop))
    watcher.start()
    try:
        if develop:
            with hti:
                paths = hti.screenshot(html_str=PAGE_HTML, save_as=f'{label}.png')
                profile = hti.browser._user_data_dir
                print('profile:', profile)
                for root, folders, files in os.walk(profile):
                    depth = root[len(profile):].count(os.sep)
                    if depth <= 1:
                        print('  ', root, sorted(folders)[:20], files[:10])
        else:
            paths = hti.screenshot(html_str=PAGE_HTML, save_as=f'{label}.png')
        path = paths[0]
        if os.path.isfile(path):
            result = check_image(path)
        else:
            result = ('pas de fichier', path)
    except Exception as error:
        result = ('erreur', f'{type(error).__name__}: {error}')
    finally:
        stop.set()
        watcher.join()
    print('crashpad:')
    for line in sorted(lines):
        print('  ', line[:400])
    print(f'RESULT #75 {label}: {result}', flush=True)


if __name__ == '__main__':
    main(sys.argv[1])
