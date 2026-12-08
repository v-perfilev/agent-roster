#!/usr/bin/env python3
"""Workers' browser: screenshot and inspect a local page through the agent-roster browser broker.

  python3 browser.py http://127.0.0.1:5173/ --out home.png                    desktop screenshot
  python3 browser.py http://127.0.0.1:5173/ --viewport 390x844 --out m.png    mobile
  python3 browser.py URL --click "text=Start" --fill "#name=Ann" --press Enter --wait 500 --out after.png
  python3 browser.py URL --session s1 --fill "#email=a@b.c" --fill "#password=..." --click "text=Log in"
  python3 browser.py --session s1 --goto URL2 --out page2.png     same tab, still logged in (30 idle minutes)
  python3 browser.py --session s1 --close

Actions run in the order given.

Prints title, final URL, console errors, failed requests and the visible text; writes the PNG. Open the PNG with
your image viewing tool to judge layout and visual quality. Any http(s) page: local (127.0.0.1/localhost) or
external.
"""
import argparse
import base64
import json
import os
import sys
import urllib.request


class Step(argparse.Action):
    """Keep the actions in the order they were given (fill the form, then click "Log in")."""

    def __call__(self, parser, ns, value, option=None):
        kind = option.lstrip('-')
        value = value.split('=', 1) if kind == 'fill' else int(value) if kind in ('wait', 'scroll') else value
        ns.steps.append({kind: value})


def request(a):
    """(path, body) for the broker from the parsed arguments."""
    if a.close:
        return '/close', {'session': a.session}
    w, h = (int(x) for x in a.viewport.lower().split('x'))
    return '/shot', {'url': a.url, 'viewport': [w, h], 'actions': a.steps, 'full_page': not a.no_full_page,
                     'session': a.session}


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('url', nargs='?'); p.add_argument('--out', default='screenshot.png')
    p.add_argument('--viewport', default='1280x800'); p.add_argument('--session')
    p.add_argument('--close', action='store_true', help='close the session')
    for name in ('--click', '--fill', '--press', '--wait', '--scroll', '--goto'):
        p.add_argument(name, action=Step, dest='steps')
    p.add_argument('--no-full-page', action='store_true')
    p.set_defaults(steps=[])
    return p


def main():
    p = parser()
    a = p.parse_args()
    if not a.close and not a.url and not a.session:
        p.error('a URL, or --session to continue an open session')
    path, body = request(a)
    port = os.environ.get('BROWSER_BROKER_PORT', '41999')
    req = json.dumps(body).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:%s%s' % (port, path), data=req,
                                                           headers={'content-type': 'application/json'}), timeout=90) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        out = json.loads(e.read() or b'{}')
    except OSError as e:
        sys.exit('browser broker unavailable on 127.0.0.1:%s (%s)' % (port, e))
    if out.get('error'):
        sys.exit('browser: ' + out['error'])
    if a.close:
        print('session %s closed' % a.session)
        return
    with open(a.out, 'wb') as f:
        f.write(base64.b64decode(out.pop('png')))
    out['screenshot'] = os.path.abspath(a.out)
    print(json.dumps(out, indent=1, ensure_ascii=False))


if __name__ == '__main__':
    main()
