"""Claude Code (`claude`): workers, the zero-inference usage report, and the Supervisor through Hermes' Claude
subscription provider plugin."""
from __future__ import annotations

import json
import re
import sys

from . import common

NAME = 'claude'
LABEL = 'Claude Code'
EXECUTABLE = 'claude'
LOGIN = 'claude, then /login'
CONFIG_PATHS = ('~/.claude', '~/.claude.json')
FORBIDDEN_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_BASE_URL', 'CLAUDE_CODE_USE_BEDROCK',
                 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')
MODELS = re.compile(r'(opus|sonnet|haiku|claude)', re.I)   # bare model names of this CLI ("sonnet")
PROMPT_ON_STDIN = True
CAN_COMMIT = True
LINUX_SANDBOX_NEEDS = ('bwrap', 'socat')
# The Supervisor runs inside Hermes; this is the subscription-compliant Hermes provider for this CLI.
HERMES_PROVIDER = 'claude-subscription-directsdk-experimental'
HERMES_PLUGIN_INSTALL = 'hermes plugins install claude-subscription-directsdk'


def settings(workspace, team, deny, git_write):
    """Claude Code's own sandbox: Bash confined to the worktree (+ git dir), credentials unreadable."""
    # failIfUnavailable: without it Claude Code runs commands UNSANDBOXED when its sandbox cannot start (e.g. socat
    # missing on Linux) — found on a real server. With it, the run refuses to start and the card goes to another CLI.
    sandbox = {'enabled': True, 'failIfUnavailable': True, 'autoAllowBashIfSandboxed': True, 'allowUnsandboxedCommands': False,
               'filesystem': {'allowWrite': [workspace] + git_write + ['/tmp', '/private/tmp'], 'denyRead': deny}}
    # Any host: on Linux the sandbox has no network of its own, everything goes through its proxy, which lets every
    # host through ("*"); ssh to the team's GPU machines uses it too (the team's ssh_config, roster/ssh_connect.py).
    sandbox['network'] = {'allowedDomains': ['*'],
                          'allowLocalBinding': True}
    if sys.platform.startswith('linux'):
        # Claude Code's seccomp helper (it blocks unix sockets and nested user namespaces) needs capabilities in a
        # nested namespace, which Ubuntu's AppArmor rule for bubblewrap denies to everything inside the sandbox. Without
        # the helper, bubblewrap itself (--disable-userns) blocks nested namespaces. Unix sockets: the account's
        # sockets (systemd, D-Bus, tmux) are hidden by the filesystem rules, and the network namespace hides the host's
        # abstract ones. Verified on Ubuntu 26.04.
        sandbox['network']['allowAllUnixSockets'] = True
    return json.dumps({'sandbox': sandbox, 'permissions': {'deny': ['Read(%s/**)' % d for d in deny] +
                                                           ['Bash(git push:*)', 'Bash(git remote:*)']}})


def command(exe, model, workspace, rundir, team, resume, readonly, prompt, deny, git_write, effort=None):
    argv = [exe, '-p', '--output-format', 'json', '--permission-mode', 'plan' if readonly else 'acceptEdits',
            '--allowedTools', 'Read,Glob,Grep,WebSearch,WebFetch' if readonly else
            'Read,Write,Edit,MultiEdit,Glob,Grep,Bash,WebSearch,WebFetch,TodoWrite,Task',
            '--settings', settings(workspace, team, deny, git_write)]
    return argv + (['--model', model] if model else []) + (['--effort', effort] if effort else []) + \
        (['--resume', resume] if resume else [])


def result(rundir, exit_code):
    out, err = common.read(rundir / 'stdout.log'), common.read(rundir / 'stderr.log')
    data = common.last_json(out)
    text = data.get('result') if isinstance(data.get('result'), str) else ''
    is_error = bool(data.get('is_error'))
    ok = exit_code == 0 and bool(text.strip()) and not is_error
    # The error text is what the usage-limit check reads: never the agent's answer, which may talk about quotas.
    errors = ([text] if is_error else []) + [common.not_json(out)[-1500:], err[-2000:]]
    return ok, text.strip(), '\n'.join(e for e in errors if e.strip())


def session_id(event):
    return event.get('session_id')


def usage(event):
    out = dict(event.get('usage') or {}) if isinstance(event.get('usage'), dict) else {}
    if event.get('type') == 'result':
        out.update({k: event[k] for k in ('num_turns', 'duration_ms') if isinstance(event.get(k), (int, float))})
    return out


def fetch_quota(exe, timeout, env):
    raw = common.run([exe, '-p', '/usage', '--output-format', 'stream-json', '--verbose', '--tools', '',
                      '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--no-session-persistence'], timeout, env)
    return parse_quota([json.loads(x) for x in raw.splitlines() if x.strip().startswith('{')])


def parse_quota(events):
    report = next((e['usage_report'] for e in events if isinstance(e.get('usage_report'), dict)), None)
    final = next((e for e in reversed(events) if e.get('type') == 'result'), {})
    # Refuse anything that looks like a model turn: /usage must be a zero-inference local command.
    if report is None or final.get('is_error') or final.get('num_turns') not in (0, None) or \
            final.get('duration_api_ms') not in (0, None):
        raise ValueError('no local Claude usage report')
    rows = []
    for b in report['rate_limits']['limits']:
        model = (((b.get('scope') or {}).get('model') or {}).get('display_name') or '').lower()
        rows.append(common.bucket(b['kind'] + (':' + model if model else ''), 100 - b['percent'], b.get('resets_at')))
    return rows


def plan_wide(bucket):
    """Model-scoped buckets ('weekly_scoped:opus') only limit that model."""
    return ':' not in bucket


def backup_command(exe, prompt, repo, schema, workdir, deny):
    argv = [exe, '-p', '--output-format', 'json', '--permission-mode', 'plan', '--json-schema', json.dumps(schema)]
    return argv, prompt


def backup_text(stdout, workdir):
    data = common.last_json(stdout)
    text = data.get('structured_output') or data.get('result') or ''
    return json.dumps(text) if isinstance(text, dict) else text
