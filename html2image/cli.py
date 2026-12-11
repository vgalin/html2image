""" html2image Command Line Interface
"""

import argparse
import os
import sys
import warnings

from html2image import Html2Image
from html2image.browsers.browser import BiDiBrowser, CDPBrowser
from html2image.browsers.search_utils import ENV_VAR_LOOKUP_TOGGLE
from html2image.exceptions import (
    BrowserNotFoundError,
    CaptureTooLargeError,
    ElementNotFoundError,
    FullPageWarning,
    Html2ImageError,
)
from html2image.html2image import browser_map


# Options that cannot be used with --pdf.
PDF_CONFLICTS = (
    'size', 'selector', 'selector_padding', 'skip_missing', 'full_page',
    'full_page_profile',
)

# Options that only have an effect with another one.
REQUIRED_OPTIONS = {
    'paper_size': 'pdf',
    'landscape': 'pdf',
    'margin': 'pdf',
    'selector_padding': 'selector',
    'skip_missing': 'selector',
    'full_page_profile': 'full_page',
}


class HelpFormatter(argparse.ArgumentDefaultsHelpFormatter):
    """Show the default values, except those of switches, the empty ones
    and those written in the help.
    """

    def _get_help_string(self, action):
        if (
            action.nargs == 0
            or action.default in (None, [])
            or 'Default' in action.help
        ):
            return action.help
        return super()._get_help_string(action)


def size_type(string):
    try:
        width, height = map(int, string.split(','))
        if width <= 0 or height <= 0:
            raise argparse.ArgumentTypeError(
                'Width and height must be positive integers.'
            )
        return width, height
    except ValueError:  # incorrect number of values
        raise argparse.ArgumentTypeError(
            f"Size should be W,H (e.g., 1920,1080), instead got '{string}'"
        )
    except Exception as e:  # unexpected errors
        raise argparse.ArgumentTypeError(f"Invalid size format '{string}': {e}")


def paper_size_type(string):
    """Return a paper name, or a (width, height) pair of lengths."""
    if ',' not in string:
        return string
    lengths = tuple(string.split(','))
    if len(lengths) != 2:
        raise argparse.ArgumentTypeError(
            'Paper size should be a name or W,H (e.g., 10cm,15cm), '
            f"instead got '{string}'"
        )
    return lengths


def option_name(dest):
    return '--' + dest.replace('_', '-')


def build_parser():
    parser = argparse.ArgumentParser(
        # hti or html2image, without the path that recent versions of
        # Python show in front of the usage and the errors.
        prog=os.path.splitext(os.path.basename(sys.argv[0]))[0],
        description='Take screenshots or save PDF files of URLs, HTML or '
                    'other files with html2image.',
        formatter_class=HelpFormatter,
    )

    # Html2Image instantiation arguments
    group_hti_init = parser.add_argument_group('Html2Image Instance Configuration')
    group_hti_init.add_argument(
        '--output-path', '-o',
        default=os.getcwd(),
        metavar='PATH',
        help='Directory to save the files in.'
    )
    group_hti_init.add_argument(
        '--browser',
        default='chrome',
        choices=list(browser_map),
        help='Browser to use for screenshots.'
    )
    group_hti_init.add_argument(
        '--browser-executable',
        default=None,
        metavar='PATH',
        help='Path to the browser executable. Auto-detected if not provided.'
    )
    group_hti_init.add_argument(
        '--cdp-port',
        type=int,
        default=None,
        metavar='PORT',
        help='Fixed CDP port for the chrome and edge browsers. '
             'Chosen automatically if not provided.'
    )
    group_hti_init.add_argument(
        '--bidi-port',
        type=int,
        default=None,
        metavar='PORT',
        help='Fixed BiDi port for the firefox browser. '
             'Chosen automatically if not provided.'
    )
    group_hti_init.add_argument(
        '--temp-path',
        default=None,
        metavar='PATH',
        help="Directory for temporary files. Defaults to system temp directory within an 'html2image' subfolder."
    )
    group_hti_init.add_argument(
        '--keep-temp-files',
        action='store_true',
        help='Do not delete temporary files after use.'
    )
    group_hti_init.add_argument(
        '--custom-flags',
        nargs='*',
        action='extend',
        default=[],  # If not provided, defaults are used
        metavar='FLAG',
        help='Flags to pass to the browser, instead of its default flags. '
             'Write each flag after an equals sign, and repeat the option '
             'for several flags (e.g., --custom-flags=--no-sandbox '
             '--custom-flags=--disable-gpu).'
    )
    group_hti_init.add_argument(
        '--browser-start-timeout',
        type=float,
        default=None,
        metavar='SECONDS',
        help='Longest wait for the browser to start. Defaults to the '
             'HTML2IMAGE_BROWSER_START_TIMEOUT environment variable, '
             'or 120.'
    )
    group_hti_init.add_argument(
        '--page-load-timeout',
        type=float,
        default=None,
        metavar='SECONDS',
        help='Longest wait for a page to load. Defaults to the '
             'HTML2IMAGE_PAGE_LOAD_TIMEOUT environment variable, or 30.'
    )
    group_hti_init.add_argument(
        '--allow-scripts-to-read-files',
        action='store_true',
        help='Let JavaScript in your HTML read other files on your disk. '
             'Only use it with HTML that you wrote or fully trust.'
    )
    group_hti_init.add_argument(
        '--no-add-doctype',
        dest='add_doctype',
        action='store_false',
        help='Do not start the pages of --html-string with '
             '<!DOCTYPE html>, to get the rendering of html2image 2.x.'
    )
    group_hti_init.add_argument(
        '--no-wrap-html',
        dest='wrap_html',
        action='store_false',
        help='Capture each --html-string as it is, without adding <html>, '
             '<head> and <body> tags. Cannot be used with --css-string.'
    )

    # Screenshot sources arguments
    group_sources = parser.add_argument_group(
        'Sources (at least one type is required)'
    )
    group_sources.add_argument(
        '--url', '-U',
        nargs='*', default=[],
        metavar='URL',
        help='URL(s) to screenshot.'
    )
    group_sources.add_argument(
        '--html-file',
        nargs='*', default=[],
        metavar='FILE',
        help='HTML file(s) to screenshot.'
    )
    group_sources.add_argument(
        '--html-string',
        nargs='*', default=[],
        metavar='STRING',
        help='HTML string(s) to screenshot.'
    )
    group_sources.add_argument(
        '--css-file',
        nargs='*', default=[],
        metavar='FILE',
        help='CSS file(s) to load. Used by HTML files or applied with HTML strings.'
    )
    group_sources.add_argument(
        '--css-string',
        nargs='*', default=[],
        metavar='STRING',
        help='CSS string(s) to apply. Combined and used with HTML strings.'
    )
    group_sources.add_argument(
        '--other-file', '-O',
        nargs='*', default=[],
        metavar='FILE',
        help='Other file(s) to screenshot (e.g., SVG).'
    )

    # Screenshot output control arguments
    group_output_ctrl = parser.add_argument_group('Output Options')
    group_output_ctrl.add_argument(
        '--save-as', '-S',
        nargs='+', default=None,  # html2image handles default naming
        metavar='FILENAME',
        help='Filename(s) for the output files. If not provided or fewer '
             'names than items, names are auto-generated.'
    )
    group_output_ctrl.add_argument(
        '--size', '-s',
        nargs='*', default=[],
        type=size_type,
        metavar='W,H',
        help='Size(s) of the browser window as W,H. One size applies to '
             'all the pages. With several sizes, each one applies to the '
             'matching page, and the last one is repeated if there are '
             'more pages than sizes. Default is 1920,1080.'
    )
    group_output_ctrl.add_argument(
        '--selector',
        nargs='+', default=None,
        metavar='SELECTOR',
        help='CSS selector(s) of the element(s) to capture instead of the '
             'window (e.g., "#card"). One image will be saved per selector '
             'and per page.'
    )
    group_output_ctrl.add_argument(
        '--selector-padding',
        type=int,
        default=0,
        metavar='PIXELS',
        help='Pixels added around each element captured with --selector. '
             'Default is 0.'
    )
    group_output_ctrl.add_argument(
        '--skip-missing',
        action='store_true',
        help='Skip the elements given by --selector that have nothing to '
             'capture, instead of exiting with an error.'
    )
    group_output_ctrl.add_argument(
        '--full-page',
        action='store_true',
        help='Capture the whole page, not only the window.'
    )
    group_output_ctrl.add_argument(
        '--full-page-profile',
        choices=['fast', 'balanced', 'robust'],
        default=None,
        help='How long to wait for the content that loads as the page is '
             'scrolled, with --full-page. Defaults to fast for HTML '
             'strings and files, and balanced for URLs.'
    )

    # PDF arguments
    group_pdf = parser.add_argument_group('PDF Options')
    group_pdf.add_argument(
        '--pdf',
        action='store_true',
        help='Save the pages as PDF files instead of images.'
    )
    group_pdf.add_argument(
        '--paper-size',
        type=paper_size_type,
        default=None,
        metavar='SIZE',
        help='Paper size: A3, A4, A5, Letter, Legal, Tabloid, slide, or '
             'W,H with units (e.g., 10cm,15cm). Default is A4.'
    )
    group_pdf.add_argument(
        '--landscape',
        action='store_true',
        help='Turn the paper sideways.'
    )
    group_pdf.add_argument(
        '--margin',
        default=None,
        help='Margins, written like the CSS margin property (e.g., 1cm or '
             '"5mm 1cm"). Default is 1cm, or 0 for slide.'
    )

    # General arguments
    group_general = parser.add_argument_group('General Options')
    group_general.add_argument(
        '--quiet', '-q',
        action='store_true',
        help='Hide the messages of the browser and the list of the '
             'created files.'
    )
    group_general.add_argument(
        '--verbose', '-v',
        action='store_true',
        help='Show the options used and the command that starts the '
             'browser.'
    )

    return parser


def check_usage(parser, args):
    """Exit with a usage error if no source is given, or if an option
    would have no effect.
    """
    def given(dest):
        return getattr(args, dest) != parser.get_default(dest)

    if not any([args.url, args.html_file, args.html_string, args.other_file]):
        parser.error(
            'no source given: use --url, --html-file, --html-string or '
            '--other-file'
        )

    if args.pdf:
        for dest in PDF_CONFLICTS:
            if given(dest):
                parser.error(f'{option_name(dest)} cannot be used with --pdf')
        for name in args.save_as or []:
            if not name.lower().endswith('.pdf'):
                parser.error(
                    f'{name}: --pdf only saves PDF files, give a name that '
                    'ends with .pdf'
                )
    else:
        for name in args.save_as or []:
            if name.lower().endswith('.pdf'):
                parser.error(f'{name}: add --pdf to save PDF files')

    if args.css_string and not args.wrap_html:
        parser.error('--css-string cannot be used with --no-wrap-html')

    for dest, needed in REQUIRED_OPTIONS.items():
        if given(dest) and not getattr(args, needed):
            parser.error(
                f'{option_name(dest)} only works with {option_name(needed)}'
            )


def print_error(message):
    print(f'Error: {message}', file=sys.stderr)
    return 1


def print_paths(paths, kind):
    print(f'Successfully created {len(paths)} {kind}:')
    for path in paths:
        print(f'  {path}')


def run(args):
    """Save the files asked for by `args`, and return the exit code."""
    hti_kwargs = {
        'output_path': args.output_path,
        'browser': args.browser,
        'browser_executable': args.browser_executable,
        'custom_flags': [cf.replace("'", '') for cf in args.custom_flags],
        'disable_logging': args.quiet,
        'temp_path': args.temp_path,
        'keep_temp_files': args.keep_temp_files,
        'browser_start_timeout': args.browser_start_timeout,
        'page_load_timeout': args.page_load_timeout,
        'allow_scripts_to_read_files': args.allow_scripts_to_read_files,
        'add_doctype': args.add_doctype,
        'wrap_html': args.wrap_html,
    }

    # Only pass cdp_port / bidi_port if the selected browser uses the protocol
    browser_class = browser_map[args.browser]
    for port, key, protocol, browser_type in (
        (args.cdp_port, 'browser_cdp_port', 'CDP', CDPBrowser),
        (args.bidi_port, 'browser_bidi_port', 'BiDi', BiDiBrowser),
    ):
        if port is None:
            continue
        if issubclass(browser_class, browser_type):
            hti_kwargs[key] = port
        else:
            print(
                f'Warning: --{protocol.lower()}-port is ignored: '
                f'{args.browser} does not use {protocol}.',
                file=sys.stderr,
            )

    # Filter out None values so the library defaults are used
    hti_kwargs = {k: v for k, v in hti_kwargs.items() if v is not None}

    call_kwargs = {
        'url': args.url,
        'html_file': args.html_file,
        'html_str': args.html_string,
        'css_file': args.css_file,
        'css_str': args.css_string,
        'other_file': args.other_file,
        'save_as': args.save_as,
    }
    if args.pdf:
        call_name, kind = 'PDF', 'PDF file(s)'
        call_kwargs.update(
            paper_size=args.paper_size,
            landscape=args.landscape or None,
            margin=args.margin,
        )
    else:
        call_name, kind = 'Screenshot', 'image(s)'
        call_kwargs.update(
            size=args.size,  # Pass the list of sizes directly from --size
            selector=args.selector,
            selector_padding=args.selector_padding,
            skip_missing=args.skip_missing,
            full_page=args.full_page,
            full_page_profile=args.full_page_profile,
        )
    call_kwargs = {k: v for k, v in call_kwargs.items() if v is not None}

    try:
        hti = Html2Image(**hti_kwargs)

        if args.verbose:
            # The `print_command` attribute is specific to some browsers.
            if hasattr(hti.browser, 'print_command'):
                hti.browser.print_command = True
                print(
                    'Verbose mode: Browser commands will be printed for '
                    'compatible handlers.'
                )
            else:
                print(
                    'Verbose mode enabled. Note: Detailed browser command '
                    'printing depends on the selected browser handler.'
                )

            print('--- Html2Image Instance Configuration ---')
            for k, v in hti_kwargs.items():
                print(f'  {k}: {v}')
            print(f'--- {call_name} Call Arguments ---')
            for k, v in call_kwargs.items():
                if v or k == 'size':  # print if not empty, or always for size
                    print(f'  {k}: {v}')

        save = hti.pdf if args.pdf else hti.screenshot
        paths = save(**call_kwargs)

    except (ElementNotFoundError, CaptureTooLargeError) as error:
        # The other files were saved.
        if error.paths and not args.quiet:
            print_paths(error.paths, kind)
        return print_error(error)

    # Also a FileNotFoundError
    except BrowserNotFoundError as error:
        # With this variable, the variables that give the browser come
        # before --browser-executable, and the message names them.
        if ENV_VAR_LOOKUP_TOGGLE in os.environ:
            return print_error(error)
        return print_error(
            f'{error}\nGive the path of the browser with --browser-executable.'
        )

    except FileNotFoundError as error:
        return print_error(f'File not found: {error.filename or error}')

    # PermissionError: an image that is open in another program.
    except (
        Html2ImageError, ValueError, ImportError, PermissionError
    ) as error:
        return print_error(error)

    except Exception as error:
        print_error(f'An unexpected error occurred: {error}')
        if args.verbose:
            import traceback
            traceback.print_exc()
        return 1

    if not args.quiet:
        print_paths(paths, kind)
    return 0


def main():
    parser = build_parser()
    args = parser.parse_args()
    check_usage(parser, args)

    # The warnings will be shown after the list of the created files,
    # without the place in the code of html2image that gave them.
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always', FullPageWarning)
        exit_code = run(args)
    for warning in caught:
        print(f'Warning: {warning.message}', file=sys.stderr)

    if exit_code:
        sys.exit(exit_code)


if __name__ == '__main__':
    main()
