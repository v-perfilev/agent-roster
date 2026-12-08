"""Codex CLI (`codex`): workers in its permission-profile sandbox, the app-server rate-limit report, and the sandbox
that previews run in."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time

from . import common

NAME = 'codex'
LABEL = 'Codex'
EXECUTABLE = 'codex'
LOGIN = 'codex login'
CONFIG_PATHS = ('~/.codex',)
FORBIDDEN_ENV = ('OPENAI_API_KEY', 'OPENAI_BASE_URL', 'CODEX_API_KEY')
MODELS = re.compile(r'^(gpt|o\d|codex)', re.I)
PROMPT_ON_STDIN = True
CAN_COMMIT = False        # its sandbox keeps .git read-only: the runner commits for it
HERMES_PROVIDER = None


def permissions(deny, network=True, base=':workspace', name='roster'):
    """A Codex permission profile on top of a built-in one, with the credential directories not readable."""
    denied = ', '.join('"%s" = "none"' % p for p in deny)
    return ['-c', 'permissions.%s.extends="%s"' % (name, base), '-c', 'permissions.%s.filesystem={%s}' % (name, denied),
            '-c', 'permissions.%s.network.enabled=%s' % (name, 'true' if network else 'false'),
            '-c', 'default_permissions="%s"' % name]


def command(exe, model, workspace, rundir, team, resume, readonly, prompt, deny, git_write, effort=None):
    # Writes only in the worktree (.git stays read-only) and the credential directories not even readable.
    argv = [exe, 'exec', '--json', '--skip-git-repo-check', '-C', workspace, '-o', str(rundir / 'last_message.txt')]
    argv += permissions(deny, True, base=':read-only' if readonly else ':workspace')
    argv += ['-m', model] if model else []
    argv += ['-c', 'model_reasoning_effort="%s"' % effort] if effort else []
    return argv + (['resume', resume, '-'] if resume else ['-'])


def sandbox_command(exe, workdir, deny):
    """Run any command in the workers' sandbox profile (previews): writes only in workdir, credentials hidden."""
    return [exe, 'sandbox', '-C', str(workdir)] + permissions(deny, True) + ['-P', 'roster', '--']


def result(rundir, exit_code):
    out, err = common.read(rundir / 'stdout.log'), common.read(rundir / 'stderr.log')
    text = common.read(rundir / 'last_message.txt').strip()
    errors = [json.dumps(ev)[:1000] for ev in common.json_lines(out) if ev.get('type') in ('error', 'turn.failed')]
    return exit_code == 0 and bool(text) and not errors, text, '\n'.join(errors) + '\n' + err[-2000:]


def session_id(event):
    return event.get('thread_id') if event.get('type') == 'thread.started' else None


def usage(event):
    return dict(event.get('usage') or {}) if event.get('type') == 'turn.completed' else {}


def fetch_quota(exe, timeout, env):
    return parse_quota(_rpc(exe, timeout, env))


def parse_quota(obj):
    limits = obj.get('rateLimitsByLimitId') or ({obj['rateLimits'].get('limitId', NAME): obj['rateLimits']}
                                                if obj.get('rateLimits') else {})
    rows = []
    for key, b in limits.items():
        for window in ('primary', 'secondary'):
            v = b.get(window)
            if v:
                rows.append(common.bucket('%s:%s' % (key, window), 100 - v['usedPercent'], v.get('resetsAt')))
    if obj.get('ordinaryUsageAllowed') is False:
        rows.append(common.bucket('ordinary_usage_denied', 0, None))
    return rows


def plan_wide(bucket):
    return True


def _rpc(exe, timeout, env):
    p = subprocess.Popen([exe, 'app-server', '--listen', 'stdio://'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=env)
    q = queue.Queue()
    threading.Thread(target=lambda: [q.put(line) for line in p.stdout], daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        def send(obj):
            p.stdin.write(json.dumps(obj) + '\n'); p.stdin.flush()

        def receive(i):
            while True:
                line = q.get(timeout=max(0.1, deadline - time.monotonic()))
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get('id') == i:
                    if 'error' in msg:
                        raise ValueError('codex rpc error')
                    return msg['result']
        send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'agent-roster', 'version': '1.0'}}})
        receive(1); send({'method': 'initialized'}); send({'id': 2, 'method': 'account/rateLimits/read'})
        return receive(2)
    finally:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
        p.wait()


def backup_command(exe, prompt, repo, schema, workdir, deny):
    path = workdir / 'schema.json'; path.write_text(json.dumps(schema))
    argv = [exe, 'exec', '--json', '--skip-git-repo-check', '-C', repo, '--output-schema', str(path),
            '-o', str(workdir / 'last.txt')] + permissions(deny, False, base=':read-only') + ['-']
    return argv, prompt


def backup_text(stdout, workdir):
    return common.read(workdir / 'last.txt')
