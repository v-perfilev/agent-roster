"""Private previews: a branch or commit of the project served for the owner, sandboxed, with a lifetime.

The team says how its project is served, in team.json:
  "preview": {"kind": "static", "root": "dist", "build": ["npm", "run", "build"]}                       built files
  "preview": {"kind": "command", "setup": ["npm", "ci"], "command": ["npm", "run", "dev", "--", "--port", "{port}"]}
  "preview": {"kind": "compose", "file": "compose.preview.yml"}   the app with its database etc., in containers
Each preview gets its own detached checkout at an exact commit (later agent work never changes what the owner is
looking at) and a port in PORTS on 127.0.0.1. Setup, build and server run in the workers' sandbox (an agent CLI's)
(credentials unreadable, writes only in the checkout); without one nothing is started. A compose preview runs on the
host's rootless Docker (roster/containers.py): the file is checked first, and it must publish the app on
"127.0.0.1:${PREVIEW_PORT}:<port in the container>".

How the owner reaches it (host setting in ~/.agent-roster/config.json):
  "preview_access": {"address": "10.77.0.1"}   private WireGuard network (remote/wireguard-setup.sh, no accounts):
                                               a forwarder listens on that address only
  otherwise, with Tailscale installed: `tailscale serve` to the owner's tailnet (never `funnel`);
  otherwise the URL is local to this machine.
Permanent previews (hours=0) come back at the same commit and URL after a crash or reboot (retried with backoff);
temporary ones are removed when they expire or die.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import containers, quota
from .state import locked, read_json, write_json

NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,40}\Z')
PORTS = range(41000, 41900)  # remote/preview-firewall.sh admits them only on lo and the WireGuard interface
RETRY = (60, 300, 900, 3600)


def root(team):
    return quota.HOME / 'previews' / team['name']


def base_dir(team, name):
    """The preview's directory; refuses any name that could point elsewhere (names reach here from the Supervisor)."""
    if not NAME.fullmatch(name or ''):
        raise ValueError('preview name: lowercase letters, digits and hyphens')
    base = root(team) / name
    if base.resolve().parent != root(team).resolve():
        raise ValueError('bad preview name')
    return base


def records(team):
    out = []
    for p in sorted(root(team).glob('*/preview.json')):
        r = read_json(p)
        if r:
            r['alive'] = (containers.running(r['compose_project']) if r.get('compose_project') else
                          process_alive(r.get('pgid'), r.get('pstart')))
            out.append(r)
    return out


def process_start(pid):
    """Start time of a live, non-zombie process (guards against pid reuse after a reboot), or None."""
    try:
        out = subprocess.run(['ps', '-o', 'stat=', '-o', 'lstart=', '-p', str(int(pid))], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return None
    if not out or out.split()[0].startswith('Z'):
        return None
    return ' '.join(out.split()[1:])


def process_alive(pid, started):
    return bool(pid) and started is not None and process_start(pid) == started


def free_port(preferred=None):
    for port in ([preferred] if preferred else []) + list(PORTS):
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # sockets in TIME_WAIT do not block a restart
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                continue
    raise RuntimeError('no free preview port')


def tailscale_host():
    exe = shutil.which('tailscale')
    if not exe:
        return None
    try:
        st = json.loads(subprocess.run([exe, 'status', '--json'], capture_output=True, text=True, timeout=15).stdout)
        return st['Self']['DNSName'].rstrip('.') or None
    except (ValueError, KeyError, OSError, subprocess.SubprocessError):
        return None


def access_address():
    return ((read_json(quota.HOME / 'config.json', {}) or {}).get('preview_access') or {}).get('address')


def forward(address, port, target):
    """Forwarder process: address:port -> 127.0.0.1:target, plain TCP (WireGuard already encrypts)."""
    import socketserver
    import threading

    def pipe(a, b):
        try:
            while True:
                data = a.recv(65536)
                if not data:
                    break
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                upstream = socket.create_connection(('127.0.0.1', target), timeout=10)
            except OSError:
                return
            upstream.settimeout(None)
            t = threading.Thread(target=pipe, args=(upstream, self.request), daemon=True); t.start()
            pipe(self.request, upstream); t.join()

    class Server(socketserver.ThreadingTCPServer):
        address_family = socket.AF_INET6 if ':' in address else socket.AF_INET
        allow_reuse_address = True
        daemon_threads = True

    Server((address, port), Handler).serve_forever()


_SCOPE = None


def own_scope():
    """On a systemd host every preview process runs in its own transient scope: it survives a restart of the gateway
    that started it, and stopping the scope ends everything inside, whatever sessions the sandbox created."""
    global _SCOPE
    if _SCOPE is None:
        _SCOPE = []
        if sys.platform.startswith('linux') and shutil.which('systemd-run') and os.environ.get('XDG_RUNTIME_DIR'):
            probe = ['systemd-run', '--user', '--scope', '--quiet', '--collect']
            if subprocess.run(probe + ['true'], capture_output=True, timeout=20).returncode == 0:
                _SCOPE = probe
    return _SCOPE


def spawn(argv, cwd, log, env=None, unit=None):
    """Start a detached process (own session, own scope when available). Returns (proc, start time, scope unit)."""
    env = dict(env or os.environ)
    env.update({k: v for k, v in os.environ.items() if k in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')})
    scope = own_scope()
    unit = ('ah-%s-%d' % (unit or 'preview', time.time() * 1000)) if scope else None
    proc = subprocess.Popen((scope + ['--unit', unit] if scope else []) + argv, cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=log, stderr=log, env=env, start_new_session=True)
    return proc, process_start(proc.pid), unit


def start_forwarder(rec, base):
    address = access_address()
    if not address:
        return False
    root_dir = str(Path(__file__).resolve().parents[1])
    with open(base / 'forward.log', 'ab') as log:
        proc, pstart, unit = spawn([sys.executable, '-m', 'roster.preview', 'forward', address, str(rec['port']),
                                    str(rec['port'])], root_dir, log, {**os.environ, 'PYTHONPATH': root_dir},
                                   '%s-%s-forward' % (rec['team'], rec['name']))
    url = 'http://%s:%d/' % ('[%s]' % address if ':' in address else address, rec['port'])
    ok = wait_http(url, 10, proc)
    rec.update(fwd_pgid=proc.pid, fwd_pstart=pstart, fwd_unit=unit, url=url if ok else None)
    if not ok:
        kill_group(proc.pid, pstart, unit)
    return ok


def group_exists(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError, TypeError):
        return False


def process_tree_groups(pgid):
    """Process groups of the group's members and all their descendants (sandboxes start new sessions)."""
    try:
        rows = [line.split() for line in subprocess.run(['ps', '-eo', 'pid=,ppid=,pgid='], capture_output=True,
                                                          text=True, timeout=10).stdout.splitlines()]
    except (OSError, subprocess.SubprocessError):
        return {pgid}
    rows = [tuple(map(int, r)) for r in rows if len(r) == 3]
    pids = {pid for pid, _, g in rows if g == pgid} | {pgid}
    while True:
        more = {pid for pid, ppid, _ in rows if ppid in pids} - pids
        if not more:
            break
        pids |= more
    return {g for pid, _, g in rows if pid in pids} | {pgid}


def kill_group(pgid, pstart=None, unit=None):
    """Stop everything a preview process started, escalating to SIGKILL: its systemd scope when it has one, and
    every process group of its process tree. With `pstart`, a live leader must still be that process (no pid reuse);
    a group whose leader is gone keeps its id while members remain, so it is ours."""
    if unit and own_scope():
        subprocess.run(['systemctl', '--user', 'stop', unit], capture_output=True, timeout=60)
    if not pgid:
        return
    leader = process_start(pgid)
    if pstart is not None and leader is not None and leader != pstart:
        return
    groups = process_tree_groups(pgid)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for g in groups:
            try:
                os.killpg(g, sig)
            except (ProcessLookupError, PermissionError):
                pass
        for _ in range(30 if sig == signal.SIGTERM else 50):
            groups = {g for g in groups if group_exists(g)}
            if not groups:
                return
            time.sleep(0.1)


def sandboxed(argv, workdir):
    """The workers' sandbox (of an agent CLI whose sandbox runs any command): credentials hidden, writes only in the
    preview's checkout. Fails closed."""
    from . import agents, lanes
    name, exe = agents.sandbox_runner()
    if not exe:
        raise RuntimeError('previews run in an agent CLI sandbox that can run any command (%s); none is configured and '
                           'installed on this host' % ', '.join(n for n, d in agents.DRIVERS.items()
                                                                   if hasattr(d, 'sandbox_command')))
    return agents.get(name).sandbox_command(exe, workdir, lanes.credential_paths()) + list(argv)


def run_step(argv, src, log, env, timeout=900):
    """Setup/build step in its own scope/process group, removed afterwards (no leftover background processes)."""
    proc, pstart, unit = spawn(sandboxed(argv, src), src, log, env, 'step')
    groups = set()
    try:
        end = time.time() + timeout
        while proc.poll() is None:          # remember the tree while it exists: the sandbox starts new sessions
            groups |= process_tree_groups(proc.pid)
            if time.time() > end:
                return 'timed out'
            time.sleep(0.2)
        return proc.returncode
    finally:
        kill_group(proc.pid, None, unit)
        for g in groups - {proc.pid}:
            kill_group(g)


def remove_checkout(team, base):
    subprocess.run(['git', 'worktree', 'remove', '--force', str(base / 'src')], cwd=team['repo'], capture_output=True)
    subprocess.run(['git', 'worktree', 'prune'], cwd=team['repo'], capture_output=True)
    shutil.rmtree(base, ignore_errors=True)


def start(team, name, ref='HEAD', hours=24.0, recipe=None, expose=True, port=None):
    """Start (or restart) preview `name` of `ref`; hours=0 keeps it until stopped. Returns its record."""
    with locked(root(team) / ('.' + base_dir(team, name).name)):
        return _start(team, name, ref, hours, recipe, expose, port)


def stop(team, name):
    with locked(root(team) / ('.' + base_dir(team, name).name)):
        return _stop(team, name)


def _start(team, name, ref, hours, recipe, expose, port):
    base = base_dir(team, name)
    recipe = recipe or team.get('preview') or {'kind': 'static', 'root': '.'}
    kind = recipe.get('kind', 'static')
    if kind not in ('static', 'command', 'compose'):
        raise ValueError('preview kind must be "static", "command" or "compose"')
    if kind == 'compose' and not containers.available():
        raise RuntimeError('compose previews need rootless Docker on this host (install.sh --docker)')
    repo = team['repo']
    commit = subprocess.run(['git', 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}'], cwd=repo,
                            capture_output=True, text=True).stdout.strip()
    if not commit:
        raise ValueError('unknown ref %r' % ref)
    previous = read_json(base / 'preview.json') or {}
    port = port or previous.get('port')
    _stop(team, name)
    base.mkdir(parents=True, exist_ok=True)
    src = base / 'src'
    try:
        subprocess.run(['git', 'worktree', 'add', '--detach', '-f', str(src), commit], cwd=repo, check=True,
                       capture_output=True, timeout=120)
        port = free_port(port)
        env = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'LANG', 'TMPDIR', 'USER')}
        env['PORT'] = str(port)
        fmt = lambda argv: [str(a).replace('{port}', str(port)) for a in argv]
        if kind == 'compose':
            rec = compose_up(team, name, recipe, src, base, port, ref, commit, hours)
        else:
            with open(base / 'server.log', 'ab') as log:
                for step in ('setup', 'build'):
                    if recipe.get(step):
                        rc = run_step(fmt(recipe[step]), src, log, env)
                        if rc != 0:
                            raise RuntimeError('preview %s failed (%s; see %s)' % (step, rc, base / 'server.log'))
                if kind == 'static':
                    site = (src / recipe.get('root', '.')).resolve()
                    if site != src.resolve() and src.resolve() not in site.parents:
                        raise ValueError('static root must be inside the project')
                    argv = [sys.executable, '-m', 'http.server', str(port), '--bind', '127.0.0.1', '--directory', str(site)]
                else:
                    argv = fmt(recipe['command'])
                proc, pstart, unit = spawn(sandboxed(argv, src), src, log, env, '%s-%s' % (team['name'], name))
            rec = {'name': name, 'team': team['name'], 'ref': ref, 'commit': commit, 'kind': kind, 'recipe': recipe,
                   'port': port, 'pgid': proc.pid, 'pstart': pstart, 'unit': unit, 'started': time.time(),
                   'expires': time.time() + hours * 3600 if hours else None,
                   'local_url': 'http://127.0.0.1:%d/' % port, 'url': None}
            write_json(base / 'preview.json', rec)
            if not wait_http(rec['local_url'], 90, proc):
                raise RuntimeError('preview server did not answer on %s (see %s)' % (rec['local_url'], base / 'server.log'))
    except BaseException:
        _stop(team, name)
        remove_checkout(team, base)
        raise
    host = None
    if expose and not start_forwarder(rec, base):
        host = tailscale_host()
    if host:
        ts_port = 10000 + port - PORTS.start  # a stable HTTPS port per preview slot
        r = subprocess.run(['tailscale', 'serve', '--bg', '--https=%d' % ts_port, rec['local_url']],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            rec.update(url='https://%s:%d/' % (host, ts_port), ts_port=ts_port)
    rec['private'] = bool(rec['url'])
    rec['url'] = rec['url'] or rec['local_url']
    write_json(base / 'preview.json', rec)
    return rec


def project(team, name):
    return '%s-preview-%s' % (team['name'], name)


def compose_up(team, name, recipe, src, base, port, ref, commit, hours):
    """A compose preview: checked, built and started detached on the rootless Docker; the app answers on `port`."""
    file = recipe.get('file', 'compose.preview.yml')
    extra = {'PREVIEW_PORT': str(port)}
    found = containers.check_compose(src, file, extra)
    if found:
        raise RuntimeError('compose file refused: ' + '; '.join(found[:10]))
    rec = {'name': name, 'team': team['name'], 'ref': ref, 'commit': commit, 'kind': 'compose', 'recipe': recipe,
           'port': port, 'pgid': None, 'compose_project': project(team, name), 'started': time.time(),
           'expires': time.time() + hours * 3600 if hours else None,
           'local_url': 'http://127.0.0.1:%d/' % port, 'url': None}
    write_json(base / 'preview.json', rec)
    r = containers.compose(rec['compose_project'], '-f', file, 'up', '-d', '--build', '--remove-orphans', cwd=src,
                           extra_env=extra)
    with open(base / 'server.log', 'a') as log:
        log.write(r.stdout + r.stderr)
    if r.returncode:
        raise RuntimeError('compose up failed (see %s): %s' % (base / 'server.log', r.stderr.strip()[-300:]))
    if not wait_http(rec['local_url'], int(recipe.get('wait_seconds', 180))):
        raise RuntimeError('preview did not answer on %s (see %s)' % (rec['local_url'], base / 'server.log'))
    return rec


def wait_http(url, seconds, proc=None):
    end = time.time() + seconds
    while time.time() < end:
        if proc is not None and proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(url, timeout=3)
            return True
        except urllib.error.HTTPError:
            return True          # the server answers; the page itself is the app's business
        except OSError:
            time.sleep(0.5)
    return False


def _stop(team, name):
    base = base_dir(team, name)
    rec = read_json(base / 'preview.json')
    if not rec:
        if base.exists():
            remove_checkout(team, base)
        return False
    if rec.get('ts_port') and shutil.which('tailscale'):
        subprocess.run(['tailscale', 'serve', '--https=%d' % rec['ts_port'], 'off'], capture_output=True, timeout=30)
    kill_group(rec.get('fwd_pgid'), rec.get('fwd_pstart'), rec.get('fwd_unit'))
    kill_group(rec.get('pgid'), rec.get('pstart'), rec.get('unit'))
    if rec.get('compose_project'):
        containers.compose(rec['compose_project'], 'down', '-v', '--remove-orphans', timeout=300)
    remove_checkout(team, base)
    return True


def cleanup(team, now=None):
    """Called by the lane runner: stop expired or dead temporary previews, bring permanent ones back (same commit and
    URL, with backoff when that fails), restore a dead private-access forwarder. Returns what it did."""
    now = now or time.time()
    done = []
    for r in records(team):
        with locked(root(team) / ('.' + r['name'])):
            what = _cleanup_one(team, r, now)
        if what:
            done.append(what)
    return done


def _cleanup_one(team, r, now):
    name = r['name']
    current = read_json(root(team) / name / 'preview.json')
    if not current or current.get('started') != r.get('started'):
        return None                                  # stopped or restarted by the Supervisor meanwhile
    if r.get('expires') and (r['expires'] < now or not r['alive']):
        _stop(team, name)
        return name
    if not r['alive']:
        if r.get('retry_at', 0) > now:
            return None
        old = {k: v for k, v in r.items() if k != 'alive'}
        try:
            new = _start(team, name, r['commit'], 0, r.get('recipe'), True, r.get('port'))
            new['ref'] = r.get('ref'); write_json(root(team) / name / 'preview.json', new)
            return name + ' (restarted)'
        except Exception as exc:  # whatever went wrong, a permanent preview is kept and retried, never lost
            failures = old.get('failures', 0) + 1
            old.update(failures=failures, error=str(exc)[:300],
                       retry_at=now + RETRY[min(failures, len(RETRY)) - 1], pgid=None, fwd_pgid=None)
            base = root(team) / name; base.mkdir(parents=True, exist_ok=True)
            write_json(base / 'preview.json', old)
            return '%s (restart failed, retry later: %s)' % (name, str(exc)[:200])
    if access_address() and not process_alive(r.get('fwd_pgid'), r.get('fwd_pstart')):
        base = root(team) / name
        if start_forwarder(r, base):
            write_json(base / 'preview.json', {k: v for k, v in r.items() if k != 'alive'})
            return name + ' (private access restored)'
    return None

if __name__ == '__main__' and sys.argv[1:2] == ['forward']:
    forward(sys.argv[2], int(sys.argv[3]), int(sys.argv[4]))
