"""`agent-roster doctor`: is this host ready? No model calls."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from . import agents, quota
from .install import ROOT, hermes_root
from .state import read_json

# Membership in any of these is root on the host, reachable from inside a worker sandbox.
ROOT_GROUPS = ('docker', 'lxd', 'incus-admin', 'libvirt', 'disk')


def run(argv, timeout=60, **kw):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kw)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, str(exc)


def checks():
    """Yield (status, what, detail): status is ok | warn | FAIL."""
    yield ('ok' if sys.version_info >= (3, 9) else 'FAIL'), 'python', sys.version.split()[0]
    rc, out = run(['hermes', '--version'])
    version = re.search(r'Hermes Agent v(\d+\.\d+\.\d+)', out) if rc == 0 else None
    tested = re.search(r'HERMES_REF:-v([\d.]+)', (ROOT / 'install.sh').read_text())
    if not version:
        yield 'FAIL', 'hermes', 'not installed (install.sh)'
    elif tested and version.group(1) != tested.group(1):
        yield 'warn', 'hermes', 'v%s, but this harness is tested with v%s: re-run install.sh' % (version.group(1),
                                                                                                tested.group(1))
    else:
        yield 'ok', 'hermes', out.splitlines()[0]
    root = hermes_root()
    sup = agents.supervisor()
    if not sup:
        yield 'FAIL', 'supervisor agent', 'the Supervisor runs on %s: add it to "agents" in %s' % (
            ' or '.join(agents.supervisor_capable()), quota.HOME / 'config.json')
    else:
        provider = agents.get(sup).HERMES_PROVIDER
        plugin = root / 'plugins' / provider
        yield ('ok' if (plugin / 'plugin.yaml').exists() else 'FAIL'), 'supervisor provider (%s)' % sup, \
            str(plugin) if plugin.exists() else 'missing: ' + agents.get(sup).HERMES_PLUGIN_INSTALL
    for name in agents.unknown():
        yield 'FAIL', 'agents', 'no driver for %r in config.json "agents" (known: %s)' % (name, ', '.join(agents.DRIVERS))

    snap = quota.refresh()  # reads each agent's usage without a model turn; fails when not logged in
    for cli, settings in agents.configured().items():
        driver = agents.get(cli)
        if not agents.executable(cli):
            yield 'FAIL', driver.EXECUTABLE, 'not installed (install.sh --agents ...)'; continue
        if settings['limit'] == 0 and cli != sup:
            yield 'ok', driver.EXECUTABLE, 'installed, not used for workers (limit 0)'; continue
        err = (snap.get(cli) or {}).get('error')
        yield ('warn' if err else 'ok'), '%s login' % driver.EXECUTABLE, \
            ('cannot read usage (%s): log in with `%s`' % (str(err)[:120], driver.LOGIN)) if err else \
            'subscription usage readable; up to %d workers at a time' % settings['limit']

    if sys.platform.startswith('linux'):   # programs an agent CLI's sandbox needs on Linux
        for cli in agents.configured():
            for tool in getattr(agents.get(cli), 'LINUX_SANDBOX_NEEDS', ()):
                yield ('ok' if shutil.which(tool) else 'FAIL'), tool, 'present' if shutil.which(tool) else \
                    'missing: %s workers cannot start their sandbox (sudo apt install %s)' % (cli, tool)
    if sys.platform.startswith('linux'):
        rc, out = run(['bwrap', '--unshare-user', '--ro-bind', '/', '/', 'true'])
        yield ('ok' if rc == 0 else 'FAIL'), 'bubblewrap sandbox', 'works' if rc == 0 else out[-200:] or 'missing'

    cfg = read_json(quota.HOME / 'config.json', {}) or {}
    browser = cfg.get('browser')
    if browser:
        pw = Path(os.path.expanduser(browser.get('playwright_dir', ''))) / 'node_modules' / 'playwright'
        yield ('ok' if pw.exists() else 'FAIL'), 'browser for workers', str(pw) if pw.exists() else 'playwright missing'
        if browser.get('headed'):
            yield ('ok' if shutil.which('xvfb-run') else 'FAIL'), 'virtual display', \
                'xvfb-run present' if shutil.which('xvfb-run') else 'browser.headed needs it: sudo apt install xvfb'
        if browser.get('no_sandbox'):
            yield 'warn', 'browser sandbox', 'off (browser.no_sandbox): pages run without Chromium\'s own sandbox'
        port = browser.get('port', 41999)
        with socket.socket() as s:
            up = s.connect_ex(('127.0.0.1', port)) == 0
        yield ('ok' if up else 'warn'), 'browser broker', 'listening on %d' % port if up else 'not running (starts with the lane runner)'
    else:
        yield 'warn', 'browser for workers', 'not configured (install.sh sets it up)'

    if cfg.get('containers'):                  # install.sh --docker: previews of kind compose, team services
        from . import containers
        rc, out = run(['docker', 'info', '--format', '{{.SecurityOptions}}'], 60, env=containers.env())
        yield ('ok' if rc == 0 and 'rootless' in out else 'FAIL'), 'rootless docker', \
            'running' if rc == 0 and 'rootless' in out else (out[-160:] or 'not running: systemctl --user start docker')
        rc, out = run(['systemctl', 'is-active', 'docker.service'])
        yield ('FAIL' if out == 'active' else 'ok'), 'no root docker daemon', \
            'a root Docker daemon runs: sudo systemctl disable --now docker.service docker.socket' if out == 'active' \
            else 'ok'

    address = (cfg.get('preview_access') or {}).get('address')
    if address:
        with socket.socket(socket.AF_INET6 if ':' in address else socket.AF_INET) as s:
            try:
                s.bind((address, 0)); bound = True
            except OSError:
                bound = False
        yield ('ok' if bound else 'FAIL'), 'private preview network', \
            address if bound else '%s is not up (WireGuard: systemctl status wg-quick@wg-preview)' % address
    elif shutil.which('tailscale'):
        yield 'ok', 'private preview network', 'tailscale serve'
    else:
        yield 'warn', 'private preview network', 'none: previews only reachable on this host (install.sh --wireguard)'

    rc, groups = run(['id', '-nG'])
    risky = sorted(set(groups.split()) & set(ROOT_GROUPS))
    yield ('FAIL' if risky else 'ok'), 'no root-equivalent groups', \
        ('member of %s: agents could use it to leave their sandbox (sudo gpasswd -d %s <group>)'
         % (', '.join(risky), os.environ.get('USER', '$USER'))) if risky else 'ok'
    yield ('ok' if shutil.which('ps') else 'FAIL'), 'ps', 'present' if shutil.which('ps') else 'missing (procps)'
    if sys.platform.startswith('linux'):
        uid = os.getuid()
        sockets = [p for p in [Path('/tmp/tmux-%d' % uid)] + list(Path('/tmp').glob('ssh-*/agent.*'))
                   if p.exists() and p.stat().st_uid == uid]
        yield ('warn' if sockets else 'ok'), 'no session sockets', \
            ('%s: do not use tmux or `ssh -A` as this account (agents are kept away from known paths only)'
             % ', '.join(map(str, sockets))) if sockets else 'ok'
        rc, out = run(['sudo', '-n', 'ufw', 'status'])
        try:                       # readable without sudo (an account whose sudo asks for a password)
            conf = Path('/etc/ufw/ufw.conf').read_text()
        except OSError:
            conf = ''
        active = 'Status: active' in out or (re.search(r'^ENABLED=yes', conf, re.M) is not None and
                                              run(['systemctl', 'is-active', 'ufw'])[1] == 'active')
        yield ('ok' if active else 'warn'), 'inbound firewall', 'ufw active' if active else \
            'no host firewall: a dev server bound to 0.0.0.0 would be public. Allow ssh and WireGuard, then enable: ' \
            'sudo ufw allow <ssh port>/tcp && sudo ufw allow 51820/udp && sudo ufw enable (or use the provider firewall)'


    if shutil.which('systemctl') and sys.platform.startswith('linux'):
        rc, out = run(['systemctl', 'is-active', 'agent-roster-firewall.service'])
        yield ('ok' if out == 'active' else 'FAIL'), 'preview port firewall', out
        rc, out = run(['systemctl', '--user', 'is-active', 'agent-roster-lanes.service'])
        yield ('ok' if out == 'active' else 'FAIL'), 'lane runner service', out
    rc, out = run(['hermes', 'gateway', 'status'], 60)
    yield ('ok' if rc == 0 and 'not running' not in out.lower() else 'warn'), 'hermes gateway', \
        (out.splitlines() or [''])[0][:160]

    teams = sorted((quota.HOME / 'teams').glob('*.json'))
    if not teams:
        yield 'warn', 'teams', 'none yet: agent-roster init NAME'
    for path in teams:
        t = read_json(path, {}) or {}
        name = t.get('name', path.stem)
        env = root / 'profiles' / name / '.env'
        text = env.read_text() if env.exists() else ''
        has = lambda key: re.search(r'^%s=\S+' % key, text, re.M)
        missing = [k for k in ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_ALLOWED_USERS') if not has(k)]
        yield ('ok' if not missing else 'FAIL'), 'team %s: telegram' % name, \
            'bot configured' if not missing else 'no bot yet: agent-roster bot %s' % name
        rc, out = run(['hermes', '-p', t.get('profile', name), 'plugins', 'list'], 120)
        enabled = re.search(r'agent-roster\s+\S\s+enabled', out)
        yield ('ok' if enabled else 'FAIL'), 'team %s: plugin' % name, \
            'agent-roster enabled' if enabled else 'not enabled: agent-roster reconfigure %s' % name
        from . import gpu
        for machine in sorted(gpu.machines(name)):
            report = gpu.check(name, machine, install=False)
            yield ('ok' if ' ready: ' in report else 'FAIL'), 'team %s: GPU %s' % (name, machine), report[:160]
        repo = Path(t.get('repo', ''))
        hooks = subprocess.run(['git', '-C', str(repo), 'rev-parse', '--path-format=absolute', '--git-path', 'hooks'],
                               capture_output=True, text=True).stdout.strip()
        hook = Path(hooks or repo / '.git' / 'hooks') / 'pre-push'
        yield ('ok' if hook.exists() and 'agent-roster' in hook.read_text() else 'FAIL'), 'team %s: project' % name, \
            str(repo) if hook.exists() else 'pre-push guard missing: agent-roster reconfigure %s' % name


def doctor():
    worst = 0
    for status, what, detail in checks():
        mark = {'ok': '\033[32mok  \033[0m', 'warn': '\033[33mwarn\033[0m', 'FAIL': '\033[31mFAIL\033[0m'}[status]
        print('%s  %-28s %s' % (mark, what, detail))
        worst = max(worst, {'ok': 0, 'warn': 0, 'FAIL': 1}[status])
    return worst
