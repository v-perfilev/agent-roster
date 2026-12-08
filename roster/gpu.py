"""GPU machines of a team: none, one or several, switchable in one step (addresses of rented machines change often).

  agent-roster gpu TEAM                                       list the team's machines and check them
  agent-roster gpu TEAM ssh -p 2222 root@203.0.113.10 -L ...  add or replace the machine "gpu" (paste the ssh command)
  agent-roster gpu TEAM add big root@203.0.113.20:22          add or replace a named machine
  agent-roster gpu TEAM remove big
  /gpu ...                                                     the same in the team's Telegram chat (no model)

Adding or replacing a machine rewrites the team's ssh config, forgets that machine's old host key (providers reuse
addresses), checks the agents' key, installs or updates `gpujob` there and records its GPUs. Workers of a team with
machines get them in their instructions; a team without machines (e.g. a web project) never hears of GPUs. Jobs still
running on a replaced machine are not moved.

One key for all teams (~/.config/agent-roster/gpu/id_ed25519): add its public half once to the provider account
(most GPU rental services have account-level SSH keys) and every new machine accepts it. Team files: ~/.config/agent-roster/gpu/<team>/.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import time
from pathlib import Path

# Not under ~/.agent-roster: workers may not read that, but they need the team's ssh config and the agents' key.
DIR = Path(os.environ.get('AGENT_ROSTER_GPU_DIR') or Path.home() / '.config' / 'agent-roster' / 'gpu')
GPUJOB = Path(__file__).resolve().parents[1] / 'remote' / 'gpujob.py'
CONNECT = Path(__file__).resolve().parent / 'ssh_connect.py'
HOST = re.compile(r'[A-Za-z0-9.\-:\[\]]+\Z')
USER = re.compile(r'[a-z_][a-z0-9_.\-]*\Z')
NAME = re.compile(r'[a-z0-9][a-z0-9-]{0,19}\Z')
DEFAULT = 'gpu'


def key():
    return DIR / 'id_ed25519'


def team_dir(team):
    if not NAME.fullmatch(team or ''):
        raise ValueError('bad team name')
    return DIR / team


def config(team):
    return team_dir(team) / 'ssh_config'


def parse(spec):
    """(user, host, port) from `ssh -p 2222 root@203.0.113.10 -L ...`, `root@203.0.113.10:2222` or `... -p 2222`."""
    words = shlex.split(spec.strip())
    if words[:1] == ['ssh']:
        words = words[1:]
    port, target, i = 22, None, 0
    while i < len(words):
        w = words[i]
        if w == '-p' and i + 1 < len(words):
            port = words[i + 1]; i += 2; continue
        if w.startswith('-p') and w[2:].isdigit():
            port = w[2:]
        elif w in ('-L', '-R', '-D', '-i', '-o', '-l', '-J', '-F') and i + 1 < len(words):
            i += 2; continue               # forwarding and other options are the owner's own, not ours
        elif not w.startswith('-') and '@' in w and target is None:
            target = w
        i += 1
    if not target:
        raise ValueError('give the ssh command or user@host[:port] of the GPU machine')
    user, host = target.split('@', 1)
    if host.count(':') == 1 and not host.startswith('['):
        host, port = host.split(':')
    port = int(port)
    if not (USER.fullmatch(user) and HOST.fullmatch(host) and 0 < port < 65536):
        raise ValueError('unexpected user, host or port: %s' % target)
    return user, host.strip('[]'), port


def public_key():
    if not key().exists():
        DIR.mkdir(parents=True, exist_ok=True); DIR.chmod(0o700)
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-C', 'agent-roster@' + socket.gethostname(),
                        '-f', str(key())], check=True)
    return key().with_suffix('.pub').read_text().strip()


def machines(team):
    try:
        return json.loads((team_dir(team) / 'machines.json').read_text())
    except (OSError, ValueError):
        return {}


def write_if_changed(path, text):
    if not path.exists() or path.read_text() != text:
        tmp = path.with_name('.' + path.name + '.tmp')
        tmp.write_text(text)
        os.replace(tmp, path)


def save(team, ms):
    d = team_dir(team); d.mkdir(parents=True, exist_ok=True)
    write_if_changed(d / 'machines.json', json.dumps(ms, indent=1))
    # ssh through the sandbox's proxy where a worker's sandbox has no direct network (roster/ssh_connect.py)
    connect = DIR / 'ssh_connect.py'
    write_if_changed(connect, CONNECT.read_text())
    blocks = ['Host %s\n  HostName %s\n  User %s\n  Port %d\n  IdentityFile %s\n  IdentitiesOnly yes\n'
              '  StrictHostKeyChecking accept-new\n  UserKnownHostsFile %s\n  ServerAliveInterval 30\n'
              '  ProxyCommand /usr/bin/env python3 %s %%h %%p\n'
              % (n, m['host'], m['user'], m['port'], key(), d / ('known_hosts.' + n), connect)
              for n, m in sorted(ms.items())]
    write_if_changed(d / 'ssh_config', '\n'.join(blocks))


def ssh(team, name, *remote, stdin=None, timeout=60):
    return subprocess.run(['ssh', '-F', str(config(team)), '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15', name,
                           *remote], input=stdin, capture_output=True, timeout=timeout)


def check(team, name, install=True):
    """Reach a machine with the agents' key, install/update gpujob, record its GPUs. Returns a short report."""
    try:
        r = ssh(team, name, 'true')
        if r.returncode:
            err = (r.stderr.decode(errors='replace').strip().splitlines() or [''])[-1]
            if 'Permission denied' in err:
                return ('%s does not accept the agents\' key yet. Add it once to the provider account (account-level '
                        'SSH keys: new machines get it automatically) or to ~/.ssh/authorized_keys there, '
                        'then add the machine again:\n%s' % (name, public_key()))
            return '%s unreachable: %s' % (name, err)
        if install:
            r = ssh(team, name, 'mkdir -p .local/bin && cat > .local/bin/gpujob.new && chmod +x .local/bin/gpujob.new && '
                    'mv .local/bin/gpujob.new .local/bin/gpujob', stdin=GPUJOB.read_bytes())
            if r.returncode:
                return '%s: could not install gpujob: %s' % (name, r.stderr.decode(errors='replace').strip()[-200:])
        r = ssh(team, name, '.local/bin/gpujob', 'gpus')
        if r.returncode:
            return '%s: gpujob failed: %s' % (name, (r.stderr or r.stdout).decode(errors='replace').strip()[-200:])
        info = json.loads(r.stdout)
        cards = list((info.get('models') or {}).values()) or ['GPU'] * len(info.get('devices') or [])
        summary = ', '.join('%d× %s' % (cards.count(c), c) for c in dict.fromkeys(cards)) or 'no GPUs found'
        ms = machines(team)
        if name in ms:
            ms[name].update(gpus=summary, checked=time.time()); save(team, ms)
        busy = info.get('busy') or []
        return '%s ready: %s%s' % (name, summary, ('; busy now: GPU %s' % ', '.join(busy)) if busy else '')
    except subprocess.TimeoutExpired:
        return '%s did not answer in time' % name
    except ValueError:
        return '%s: unexpected answer from gpujob' % name


def add(team, name, spec):
    if not NAME.fullmatch(name or ''):
        raise ValueError('machine name: lowercase letters, digits and hyphens (up to 20)')
    user, host, port = parse(spec)
    public_key()
    ms = machines(team)
    old = ms.get(name)
    ms[name] = {'user': user, 'host': host, 'port': port}
    (team_dir(team) / ('known_hosts.' + name)).unlink(missing_ok=True)   # a new machine may reuse an old address
    save(team, ms)
    note = (' (replaces %s@%s:%d; jobs still running there are not moved)' % (old['user'], old['host'], old['port'])
            if old and (old['user'], old['host'], old['port']) != (user, host, port) else '')
    return 'Machine %s = %s@%s:%d%s. %s' % (name, user, host, port, note, check(team, name))


def remove(team, name):
    ms = machines(team)
    if name not in ms:
        return 'No machine %s.' % name
    del ms[name]
    (team_dir(team) / ('known_hosts.' + name)).unlink(missing_ok=True)
    save(team, ms)
    return 'Machine %s removed.' % name


def command(team, args=''):
    """`agent-roster gpu TEAM ...` and `/gpu ...`."""
    words = (args or '').split()
    try:
        if not words:
            ms = machines(team)
            if not ms:
                return ('No GPU machines for %s. Add one by pasting its ssh command: /gpu ssh -p PORT user@host '
                        '(or /gpu add NAME ssh ...).' % team)
            return '\n'.join('%s (%s@%s:%d): %s' % (n, m['user'], m['host'], m['port'], check(team, n, install=False))
                             for n, m in sorted(ms.items()))
        if words[0] == 'remove' and len(words) == 2:
            return remove(team, words[1])
        if words == ['remove']:
            ms = machines(team)
            if len(ms) != 1:
                return 'Which one? /gpu remove NAME (machines: %s)' % (', '.join(sorted(ms)) or 'none')
            return remove(team, next(iter(ms)))
        if words[0] == 'add' and len(words) >= 3:
            return add(team, words[1], ' '.join(words[2:]))
        return add(team, DEFAULT, ' '.join(words))
    except ValueError as exc:
        return str(exc)


def worker_section(team):
    """Instructions for the team's workers, or '' when the team has no GPU machines."""
    ms = machines(team)
    if not ms:
        return ''
    save(team, ms)          # a config written by an older harness gets the current form
    cfg = config(team)
    lines = ['## GPU machines (run GPU work there, never locally)',
             'Use only the team\'s compute config: `S="ssh -F %s"` (your sandbox cannot read ~/.ssh).' % cfg]
    for n, m in sorted(ms.items()):
        lines.append('- `%s`: %s' % (n, m.get('gpus') or 'GPUs not checked yet'))
    first = sorted(ms)[0]
    lines += ['Steps (shown for `%s`; any machine above works the same):' % first,
              '1. Copy the code: `rsync -a --exclude .git -e "$S" ./ %s:work/<card-id>/`' % first,
              '2. Submit: `$S %s .local/bin/gpujob submit <card-id>-<short-name> --gpus 1 --cwd work/<card-id> -- '
              'python train.py ...` — re-submitting the same name never starts a duplicate; the job survives ssh '
              'disconnects.' % first,
              '3. Poll every few minutes: `$S %s .local/bin/gpujob status <name>`, `... logs <name> --tail 50`. Long runs: '
              'put the machine and job name in your report so a follow-up card can collect the results.' % first,
              '4. Fetch results with rsync, then `... cancel <name>` for anything you no longer need. '
              '`... gpujob gpus` shows which GPUs are busy.',
              'CPU-only work (symbolic algebra, small Python checks, analysis) must not hold a GPU: submit it with '
              '`--gpus 0`, or run a check of a few seconds directly: `$S %s "cd work/<card-id> && python3 check.py"`.'
              % first]
    return '\n'.join(lines)


def summary(team):
    ms = machines(team)
    return '; '.join('%s: %s' % (n, m.get('gpus') or 'unchecked') for n, m in sorted(ms.items()))
