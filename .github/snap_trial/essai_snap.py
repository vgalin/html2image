"""Trial of html2image with the Chromium and Firefox snaps (temporary).

    python essai_snap.py <label> <chromium|firefox>

runs every case in its own process, with a time limit, and writes a table
of the results. The script lives outside the repository root, so that
`import html2image` finds the installed package of the running Python.
"""
import inspect
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
OUT = HOME / 'h2i_out'
PAGES = HOME / 'h2i_pages'
PAGE = PAGES / 'page.html'
TMPDIR = HOME / 'h2i_tmpdir'
TEMP_PATHS = {
    'tmp': None,
    'home': HOME / 'h2i_temp',
    'hidden': HOME / '.h2i_temp',
    'outtmp': None,
}
# Output folder of the 'outtmp' variant, which snaps cannot write to.
OUT_TMP = Path('/tmp/h2i_out_tmp')
EXECUTABLES = {'chromium': '/snap/bin/chromium', 'firefox': '/snap/bin/firefox'}
# Scripts that start the snap, as /usr/bin/chromium-browser and
# /usr/bin/firefox on Ubuntu.
WRAPPERS = {
    'chromium': HOME / 'wrappers' / 'chromium-browser',
    'firefox': HOME / 'wrappers' / 'firefox',
}
RED = (200, 30, 30)
BLUE = (30, 30, 200)
MARK = 'SNAPMARK'

PAGE_HTML = (
    '<html><body style="margin:0;background:white">'
    '<div style="width:600px;height:400px;background:rgb(200,30,30)"></div>'
    f'<p style="font-size:40px">{MARK}</p></body></html>'
)
TALL_HTML = (
    '<html><body style="margin:0;background:white">'
    '<div style="height:3000px;background:rgb(200,30,30)"></div>'
    '<div style="height:300px;background:rgb(30,30,200)"></div>'
    '</body></html>'
)
CASES = ['html_str', 'html_file', 'url', 'full_page', 'pdf']

# Set on the GitHub machines, and read before `browser_executable`.
ENV_VARS = [
    f'{prefix}{name}_{suffix}'
    for prefix in ('', 'HTML2IMAGE_')
    for name in ('CHROME', 'FIREFOX')
    for suffix in ('BIN', 'EXE')
]


def is_develop():
    from html2image import Html2Image
    parameters = inspect.signature(Html2Image.__init__).parameters
    return 'browser_start_timeout' in parameters


def close_to(pixel, expected):
    return all(abs(a - b) <= 25 for a, b in zip(pixel, expected))


def check_image(path, tall=False):
    from PIL import Image
    with Image.open(path) as image:
        image = image.convert('RGBA')
        width, height = image.size
        pixel = image.getpixel((100, 100))
        if not close_to(pixel[:3], RED) or pixel[3] < 200:
            return 'page absente', f'{width}x{height}, pixel {pixel}'
        if tall:
            bottom = image.getpixel((100, height - 100))
            if height < 3200 or not close_to(bottom[:3], BLUE):
                return 'incomplète', f'{width}x{height}, bas {bottom}'
        return 'OK', f'{width}x{height}'


def check_pdf(path):
    from pypdf import PdfReader
    text = ''.join(page.extract_text() for page in PdfReader(path).pages)
    if MARK in text:
        return 'OK', f'{os.path.getsize(path)} octets'
    return 'page absente', f'texte {text[:60]!r}'


def run_case(mode, finding, variant, case, name):
    """Runs one case in this process and prints its result."""
    from html2image import Html2Image
    import html2image
    print('html2image:', html2image.__file__, flush=True)
    develop = is_develop()
    output = OUT_TMP if variant == 'outtmp' else OUT
    kwargs = {'browser': mode, 'output_path': str(output), 'size': (800, 600)}
    browser = 'firefox' if mode.startswith('firefox') else 'chromium'
    if finding == 'path':
        kwargs['browser_executable'] = EXECUTABLES[browser]
    elif finding == 'wrapper':
        kwargs['browser_executable'] = str(WRAPPERS[browser])
    temp_path = TEMP_PATHS[variant.split('+')[0]]
    if temp_path is not None:
        kwargs['temp_path'] = str(temp_path)
    if develop:
        kwargs['browser_start_timeout'] = 30
    if '+port' in variant:
        kwargs['browser_cdp_port'] = 9333
    hti = Html2Image(**kwargs)
    executable = getattr(hti.browser, 'executable', None)
    print('executable:', executable, flush=True)
    if executable:
        version = subprocess.run(
            [executable, '--version'], capture_output=True, text=True,
            timeout=30,
        )
        print('version:', version.stdout.strip(), flush=True)

    if case == 'html_str':
        paths = hti.screenshot(html_str=PAGE_HTML, save_as=f'{name}.png')
    elif case == 'html_file':
        paths = hti.screenshot(html_file=str(PAGE), save_as=f'{name}.png')
    elif case == 'url':
        paths = hti.screenshot(url=PAGE.as_uri(), save_as=f'{name}.png')
    elif case == 'full_page':
        paths = hti.screenshot(
            html_str=TALL_HTML, save_as=f'{name}.png', full_page=True,
        )
    else:
        paths = hti.pdf(html_str=PAGE_HTML, save_as=f'{name}.pdf')
    path = paths[0]
    if not os.path.isfile(path):
        return 'pas de fichier', str(path)
    if case == 'pdf':
        return check_pdf(path)
    return check_image(path, tall=case == 'full_page')


def child(args):
    try:
        status, detail = run_case(*args)
    except Exception as error:
        status = 'erreur'
        detail = f'{type(error).__name__}: {error}'.replace('\n', ' ')
    print('RESULT ' + json.dumps([status, detail]), flush=True)


def supported(label, mode, case):
    if label == '2.0.7':
        if mode.startswith('firefox'):
            return False
        return case in ('html_str', 'html_file', 'url')
    return True


def plan(label, browser):
    """Returns the rows (mode, finding, variant, cases) of the table."""
    if label == '2.0.7':
        mode = 'chrome' if browser == 'chromium' else 'firefox'
        return [
            (mode, finding, variant, CASES)
            for finding in ('auto', 'path') for variant in ('tmp', 'home')
        ]
    mode = 'chrome' if browser == 'chromium' else 'firefox'
    if label == 'complements':
        return [
            (mode, 'auto', 'tmp', ['html_str']),
            (mode, 'auto', 'outtmp', ['html_str']),
            (f'{mode}-headless', 'auto', 'outtmp', ['html_str']),
        ]
    if label == 'correction':
        return [
            (mode, finding, variant, CASES)
            for finding in ('auto', 'path', 'wrapper')
            for variant in ('tmp', 'home')
        ] + [
            (f'{mode}-headless', finding, 'tmp', ['html_str', 'url'])
            for finding in ('auto', 'wrapper')
        ]
    rows = [
        (mode, finding, variant, CASES)
        for finding in ('auto', 'path') for variant in ('tmp', 'home')
    ]
    rows += [
        (mode, 'auto', 'home+TMPDIR', CASES),
        (mode, 'auto', 'hidden+TMPDIR', ['html_str']),
    ]
    if browser == 'chromium':
        rows.append((mode, 'auto', 'tmp+port', ['html_str', 'url']))
    rows += [
        (f'{mode}-headless', 'auto', variant, ['html_str', 'url'])
        for variant in ('tmp', 'home')
    ]
    return rows


def run_child(name, args, env, timeout):
    log = OUT / 'logs' / f'{name}.log'
    with open(log, 'w', encoding='utf-8') as out:
        proc = subprocess.Popen(
            [sys.executable, __file__, 'case', *args, name],
            stdout=out, stderr=subprocess.STDOUT, env=env, cwd=HOME,
            start_new_session=True,
        )
        try:
            proc.wait(timeout)
            result = None
        except subprocess.TimeoutExpired:
            result = ['délai', f'tué après {timeout} s']
        finally:
            # The browser is in the same process group.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    text = log.read_text(encoding='utf-8', errors='replace')
    for line in text.splitlines():
        if line.startswith('RESULT '):
            result = json.loads(line[len('RESULT '):])
    if result is None:
        result = ['erreur', f'code {proc.returncode}, aucun résultat']
    if result[0] != 'OK':
        print(f'--- {name}: fin du journal', flush=True)
        print('\n'.join(text.splitlines()[-12:]), flush=True)
    return result


def run_cli(browser):
    """Takes a screenshot with the hti command, as a user would."""
    output = OUT / 'cli'
    command = [
        str(Path(sys.executable).with_name('hti')),
        '--browser', 'chrome' if browser == 'chromium' else 'firefox',
        '--html-string', PAGE_HTML, '--save-as', 'cli.png',
        '--output-path', str(output), '--browser-start-timeout', '30',
    ]
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=120, cwd=HOME,
    )
    (OUT / 'logs' / 'cli.log').write_text(
        result.stdout + result.stderr, encoding='utf-8',
    )
    print(result.stdout[-2000:], result.stderr[-2000:], flush=True)
    if not (output / 'cli.png').is_file():
        return 'pas de fichier', f'code {result.returncode}'
    return check_image(output / 'cli.png')


def main(label, browser):
    for folder in (OUT / 'logs', PAGES, TMPDIR):
        folder.mkdir(parents=True, exist_ok=True)
    PAGE.write_text(PAGE_HTML, encoding='utf-8')
    wrapper = WRAPPERS[browser]
    if not wrapper.is_file():
        print(f'{wrapper}: script fait main', flush=True)
        wrapper.parent.mkdir(exist_ok=True)
        wrapper.write_text(f'#!/bin/sh\nexec {EXECUTABLES[browser]} "$@"\n')
        wrapper.chmod(0o755)
    print(wrapper.read_text(errors='replace'), flush=True)
    for name in ENV_VARS:
        if os.environ.pop(name, None) is not None:
            print(f'{name} retirée de l\'environnement', flush=True)
    import html2image
    print('html2image:', html2image.__file__, 'develop:', is_develop())
    for command in ('chromium', 'chromium-browser', 'chrome',
                    'google-chrome', 'google-chrome-stable', 'firefox'):
        print(f'which {command}:', shutil.which(command))

    lines = [
        f'### {label}, {browser} snap', '',
        '| mode | navigateur | variante | ' + ' | '.join(CASES) + ' |',
        '|' + ' --- |' * (3 + len(CASES)),
    ]
    results = []
    for mode, finding, variant, cases in plan(label, browser):
        env = dict(os.environ)
        if 'TMPDIR' in variant:
            env['TMPDIR'] = str(TMPDIR)
        cells = []
        for case in CASES:
            if case not in cases:
                cells.append('—')
                continue
            if not supported(label, mode, case):
                cells.append('n\'existe pas')
                continue
            name = f'{label}_{mode}_{finding}_{variant}_{case}'
            name = name.replace('+', '-')
            start = time.monotonic()
            status, detail = run_child(
                name, [mode, finding, variant, case], env,
                timeout=60 if label == '2.0.7' else 120,
            )
            seconds = time.monotonic() - start
            print(f'{name}: {status} ({seconds:.0f} s) {detail}', flush=True)
            results.append([name, status, round(seconds), detail])
            cells.append(f'{status} ({seconds:.0f} s)')
        lines.append(
            f'| {mode} | {finding} | {variant} | ' + ' | '.join(cells) + ' |'
        )
    if label == 'complements':
        status, detail = run_cli(browser)
        print(f'hti: {status} {detail}', flush=True)
        lines.append(f'| hti (commande) | auto | tmp | {status} |' + ' — |' * 4)
    table = '\n'.join(lines) + '\n\n'
    print(table)
    (OUT / f'resultats_{label}_{browser}.json').write_text(
        json.dumps(results, ensure_ascii=False, indent=1), encoding='utf-8',
    )
    with open(OUT / 'tableau.md', 'a', encoding='utf-8') as file:
        file.write(table)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as file:
            file.write(table)


if __name__ == '__main__':
    if sys.argv[1] == 'case':
        child(sys.argv[2:6] + [sys.argv[6]])
    else:
        main(*sys.argv[1:3])
