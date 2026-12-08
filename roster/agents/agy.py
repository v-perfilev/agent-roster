"""Antigravity CLI (`agy`, Gemini models): workers in `--sandbox`, `agy usage --json`."""
from __future__ import annotations

import json
import re

from . import common

NAME = 'gemini'
LABEL = 'Antigravity (Gemini)'
EXECUTABLE = 'agy'
LOGIN = 'agy'
CONFIG_PATHS = ('~/.gemini',)
FORBIDDEN_ENV = ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GENAI_USE_VERTEXAI')
MODELS = re.compile(r'gemini', re.I)
READONLY_WITHOUT_SHELL = True   # think-only runs may not use the shell (a refused tool ends its turn)
PROMPT_ON_STDIN = False   # print mode takes the prompt only as an argument (so its size is limited)
CAN_COMMIT = False       # its sandbox keeps .git read-only (seen on Ubuntu 26.04): the runner commits for it
HERMES_PROVIDER = None


def command(exe, model, workspace, rundir, team, resume, readonly, prompt, deny, git_write, effort=None):
    if readonly:
        # Think-only: headless agy refuses every tool it is not allowed explicitly, and its "plan" mode answers with a
        # plan to approve instead of an answer. So: the default mode, allowed to read the project and web pages only;
        # writes and commands are refused (found on a real server).
        allow = {'permissions': {'allow': ['read_file(%s)' % workspace, 'read_url(*)']}}
        mode = ['--settings', json.dumps(allow)]
    else:
        mode = ['--mode', 'auto']
    # agy's model names often carry the level already (gemini-4-neon-high): then that one counts.
    level = ['--effort', effort] if effort and not re.search(r'-(low|medium|high|xhigh|max)$', model or '') else []
    return [exe, '-p', prompt, '--output-format', 'json'] + mode + ['--sandbox'] + \
        (['--model', model] if model else []) + level + (['--conversation', resume] if resume else [])


def result(rundir, exit_code):
    out, err = common.read(rundir / 'stdout.log'), common.read(rundir / 'stderr.log')
    data = common.last_json(out)
    text = data.get('response') or data.get('result')
    text = text if isinstance(text, str) else ''
    is_error = bool(data.get('is_error')) or data.get('status') not in (None, 'SUCCESS')
    ok = exit_code == 0 and bool(text.strip()) and not is_error
    errors = ([text] if is_error else []) + ([json.dumps(data['error'])[:1000]] if is_error and data.get('error') else [])
    errors += [common.not_json(out)[-1500:], err[-2000:]]
    return ok, text.strip(), '\n'.join(e for e in errors if e.strip())


def session_id(event):
    return event.get('conversation_id') or event.get('session_id')


def usage(event):
    u = event.get('usage') or event.get('stats')
    return dict(u) if isinstance(u, dict) else {}


def fetch_quota(exe, timeout, env):
    return parse_quota(json.loads(common.run([exe, 'usage', '--json'], timeout, env)))


def parse_quota(obj):
    if obj.get('status') != 'SUCCESS':
        raise ValueError('agy usage failed')
    return [common.bucket(b['id'], 100 * b['remaining_fraction'], b.get('reset_time'))
            for g in obj['command']['data']['groups'] for b in g['buckets']]


def plan_wide(bucket):
    """Only the Gemini buckets stop the CLI; third-party models offered by agy have their own."""
    return bucket.startswith('gemini')


def backup_command(exe, prompt, repo, schema, workdir, deny):
    return [exe, '-p', prompt, '--output-format', 'json', '--mode', 'plan', '--sandbox', '--json-schema',
            json.dumps(schema)], None


def backup_text(stdout, workdir):
    data = common.last_json(stdout)
    text = data.get('structured_output') or data.get('response') or data.get('result') or ''
    return json.dumps(text) if isinstance(text, dict) else text
