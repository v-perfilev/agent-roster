"""Lane runner: Hermes Kanban cards executed by the official agent CLIs, plus the work-session watchdog.

Hermes' dispatcher runs cards assigned to Hermes profiles; external executors are "not yet a paved
path". This service fills exactly that gap, through the public `hermes kanban` CLI only:

* A card assigned to `cli-any` or `cli-<agent>` (one of the agent CLIs, roster/agents) is claimed, its git worktree
  (created by the runner in the TEAM folder, <team>/worktrees/<card>, on branch wt/<card> of the project: the project
  folder holds only the project) gets the parent cards' branches merged in, and the CLI runs there as a full
  agent (reads the repo, edits, runs commands and tests, commits). Its final report becomes the card
  summary that Hermes hands to child cards and to the Supervisor.
* Ordinary model failures are not fatal: a usage limit puts that CLI on cooldown and the card moves to
  the next CLI or back to `ready` (no failure counted) until a quota resets; other failures are retried
  once on another CLI, then the card is blocked with the evidence so the Supervisor can decide.
* One process per host, so per-CLI concurrency limits and cooldowns are shared by every team.
* A restart adopts CLIs that are still running and returns orphaned cards to `ready`; the worktree,
  and so the partial work, is kept.
* Watchdog for each team's work session (state written by the Hermes plugin): wakes the Supervisor when
  the board goes idle before the deadline, asks for periodic progress reports, and announces the
  deadline. Wake-ups are ordinary Kanban events with a `wake` subscription on the Supervisor's chat.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import agents, quota
from .state import Team

HOME = quota.HOME
# Lanes are Kanban assignees: cli-any, or a preference for one agent CLI (a preference, not a binding).
LANES = {'cli-any': None, **{'cli-' + name: name for name in agents.DRIVERS}}
# Host settings (~/.agent-roster/config.json); which agent CLIs, and how many runs of each: see roster/agents.
DEFAULTS = {'poll_seconds': 15, 'quota_refresh_minutes': 10, 'hermes': 'hermes', 'hermes_home': None}
# Team settings (team.json "workers" and "session"); "order" defaults to the host's agents in their configured order.
TEAM_DEFAULTS = {'models': {}, 'max_runtime_minutes': 120, 'attempts': 2,
                 'idle_wake_minutes': 5, 'report_every_minutes': 120, 'deadline_grace_minutes': 10,
                 'max_idle_wakes': 3, 'max_runs': 8, 'auto_finish_minutes': 30}
SUMMARY_CHARS = 6000
RUNNER_ERRORS = 2          # internal errors of the runner itself on one card before it is blocked, not retried forever
ARG_PROMPT_BYTES = 100_000  # a CLI that takes the prompt as an argument: Linux refuses one over 128 KiB
CARD_TEXT_BYTES = 48_000    # the card context Hermes builds (body, comments, parents' results) is cut to this
THINK = 'brainstorm'      # cards with this skill run think-only: no worktree, read-only, a short answer


def model_key(cli, model):
    """Cooldown key of one model of a CLI (a model-scoped usage limit)."""
    return '%s:%s' % (cli, (model or '').lower())


def model_limit_named(model, err):
    """The CLI's error names this model's own usage limit ("Fable limit reached"), not the whole plan's."""
    words = [w for w in re.split(r'[^a-z]+', (model or '').lower()) if len(w) >= 4 and w not in agents.DRIVERS
             and w != 'claude']
    return any(re.search(r'\b%s\b[^\n]{0,60}\blimit|\blimit[^\n]{0,60}\b%s\b' % (w, w), err or '', re.I) for w in words)


def card_model(card):
    """(agent, model) from a card's model override: "<agent>:<model>", "<agent>" or a bare model name its driver
    recognises; (None, None) when there is none or it is not understood."""
    value = (card.get('model_override') or '').strip()
    if not value:
        return None, None
    cli, _, model = value.partition(':')
    if cli in agents.DRIVERS:
        return cli, model.strip() or None
    name = agents.model_agent(value)
    return (name, value) if name else (None, None)


def now():
    return time.time()


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.%s.%d.tmp' % (path.name, os.getpid()))
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False)); os.replace(tmp, path)


def record(base, entry):
    """Append one attempt to the card's history (runs/<card>/attempts.json) and return the whole history."""
    history = read_json(Path(base) / 'attempts.json', []) or []
    history.append(entry)
    write_json(Path(base) / 'attempts.json', history)
    return history


def since_correction(history):
    """Attempts after the supervisor last stopped and changed the card: a correction starts afresh."""
    since = max([i for i, h in enumerate(history) if h['outcome'] == 'cancelled'] or [-1]) + 1
    return history[since:]


def unsuitable(history):
    """CLIs that cannot take this card at all (one that takes the prompt as an argument, and a longer prompt)."""
    return tuple(sorted({h['cli'] for h in history if h['outcome'] == 'unsuitable' and h.get('cli')}))


NOTES_BYTES = 4000


def role_notes(path):
    """The most recent notes of a stateful role (the file grows; the prompt gets its end)."""
    try:
        text = Path(path).read_text()
    except OSError:
        return ''
    if len(text.encode()) <= NOTES_BYTES:
        return text
    tail = text.encode()[-NOTES_BYTES:].decode('utf-8', 'ignore')
    return '[older notes in %s]\n' % path + tail[tail.find('\n') + 1:]


def load_config():
    return {**DEFAULTS, **(read_json(HOME / 'config.json', {}) or {})}


def load_teams():
    teams = []
    for p in sorted((HOME / 'teams').glob('*.json')):
        t = read_json(p)
        if t and t.get('board') and t.get('repo'):
            t = {**TEAM_DEFAULTS, 'order': agents.names(), **t}
            from .state import languages
            t['owner_language'], t['internal_language'] = languages(t)
            from . import gpu
            t['gpu_section'] = gpu.worker_section(t['name'])
            from . import containers
            t['services_section'] = containers.services_section(t)
            browser = (read_json(HOME / 'config.json', {}) or {}).get('browser')
            t['browser_port'] = (browser or {}).get('port', 41999) if browser else None
            worker = Path(t.get('team_dir', '')) / 'worker.md'
            t['worker_context'] = worker.read_text() if worker.is_file() else t.get('worker_context', '')
            teams.append(t)
    return teams


def session_path(team):
    return Team(team['name']).session_path


def update_session(team, **changes):
    """Read-modify-write of the work-session file shared with the Hermes plugin."""
    return Team(team['name']).update(**changes)


PUSH_PREFIXES = ('git@', 'ssh://', 'https://', 'http://', 'git://', 'file://', '/')
SECRET_ENV = re.compile(r'TOKEN|SECRET|PASSW|API_?KEY|_KEY$|CREDENTIAL|^AWS_|^GH_|^GITHUB_|^TELEGRAM|^HERMES_|^SSH_AUTH_SOCK$', re.I)
CREDENTIAL_PATHS = ('~/.ssh', '~/.aws', '~/.config/gh', '~/.config/gcloud', '~/.git-credentials', '~/.netrc', '~/.gnupg',
                    '~/.docker', '~/.kube', '~/.npmrc', '~/.pypirc', '~/.hermes', '~/.agent-roster',
                    '~/Library/Keychains', '~/.config/systemd')   # plus every agent CLI's own login (roster/agents)


def credential_paths():
    """Paths no worker may touch. On Linux this includes the account's runtime directory: its systemd and D-Bus
    sockets would let a sandboxed process start commands outside the sandbox (`systemd-run --user`)."""
    home = os.path.expanduser('~')
    paths = [p.replace('~', home) for p in CREDENTIAL_PATHS + tuple(agents.config_paths())]
    if sys.platform.startswith('linux'):  # also terminal multiplexers: tmux/screen would run commands outside
        for p in ('/run/user/%d' % os.getuid(), '/tmp/tmux-%d' % os.getuid(), '/run/screen', '/run/dbus'):
            if os.path.isdir(p):
                paths.append(p)
    return paths
# Git settings forced on every worker: no push to any URL, no credential helper (keychain), no ssh transport.
WORKER_GIT_CONFIG = [('url.agent-roster-push-disabled://.pushInsteadOf', p) for p in PUSH_PREFIXES] + \
    [('credential.helper', ''), ('core.sshCommand', 'false')]


def worker_env(cli, team):
    """Environment of a worker CLI: no secrets of the host, and git that cannot push anywhere.

    The CLI still finds its own subscription login (its config directory under HOME), but bot tokens, API keys,
    cloud credentials and the ssh agent are not passed on; every push URL is rewritten to an unknown scheme."""
    env = {k: v for k, v in quota.clean_env().items() if not SECRET_ENV.search(k)}
    if team.get('ssh_agent') and os.environ.get('SSH_AUTH_SOCK'):
        env['SSH_AUTH_SOCK'] = os.environ['SSH_AUTH_SOCK']  # opt-in: workers that reach the GPU host over ssh
    env['GIT_CONFIG_COUNT'] = str(len(WORKER_GIT_CONFIG))
    for i, (key, value) in enumerate(WORKER_GIT_CONFIG):
        env['GIT_CONFIG_KEY_%d' % i] = key
        env['GIT_CONFIG_VALUE_%d' % i] = value
    env['AGENT_ROSTER_WORKER'] = '1'
    env.update(GIT_AUTHOR_NAME='%s agent (%s)' % (cli, team['name']), GIT_AUTHOR_EMAIL='%s@agent-roster' % cli,
               GIT_COMMITTER_NAME='agent-roster', GIT_COMMITTER_EMAIL='lanes@agent-roster', GIT_TERMINAL_PROMPT='0')
    return env


class Hermes:
    """Thin wrapper over the public `hermes kanban` CLI."""

    def __init__(self, exe='hermes', home=None):
        self.exe = exe; self.env = dict(os.environ)
        if home:
            self.env['HERMES_HOME'] = str(home)

    def kanban(self, board, *args, parse=False, timeout=90):
        r = subprocess.run([self.exe, 'kanban', '--board', board, *args], capture_output=True, text=True,
                           timeout=timeout, env=self.env, stdin=subprocess.DEVNULL)
        if r.returncode:
            raise RuntimeError('hermes kanban %s failed: %s' % (args[0], (r.stderr or r.stdout)[-800:]))
        return json.loads(r.stdout) if parse else r.stdout

    def tasks(self, board, status=None):
        args = ['list', '--json'] + (['--status', status] if status else [])
        data = self.kanban(board, *args, parse=True)
        return data if isinstance(data, list) else data.get('tasks', [])

    def show(self, board, card):
        return self.kanban(board, 'show', card, '--json', parse=True)

    def claim(self, board, card, ttl):
        out = self.kanban(board, 'claim', card, '--ttl', str(int(ttl)))
        m = re.search(r'^Workspace:\s*(.+)$', out, re.M)
        if not m:
            raise RuntimeError('claim printed no workspace: ' + out[-300:])
        return m.group(1).strip()


# ---------------------------------------------------------------- CLI adapters

SAFE_GIT = ['-c', 'core.fsmonitor=false', '-c', 'core.hooksPath=/dev/null', '-c', 'core.untrackedCache=false']


RUNNER_IDENTITY = ['-c', 'user.name=agent-roster', '-c', 'user.email=agent-roster@localhost']


def git_run(cwd, *args):
    """git for the runner itself (it runs outside any sandbox): ignore hooks and fsmonitor a worker might plant."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    return subprocess.run(['git', *SAFE_GIT, *args], cwd=cwd, capture_output=True, text=True, timeout=300, env=env)


def git(cwd, *args, check=True):
    r = git_run(cwd, *args)
    if check and r.returncode:
        raise RuntimeError('git %s: %s' % (args[0], (r.stderr or r.stdout)[-600:]))
    return r.stdout.strip()


def unmerged(workspace):
    """Files with unresolved merge conflicts in a worktree."""
    return git(workspace, 'diff', '--name-only', '--diff-filter=U', check=False)


def git_write_paths(workspace):
    """What a commit in this worktree needs: objects, refs, logs and its own admin dir — never config or hooks."""
    try:
        git_dir = git(workspace, 'rev-parse', '--path-format=absolute', '--git-common-dir', check=False) or workspace
        own_dir = git(workspace, 'rev-parse', '--path-format=absolute', '--git-dir', check=False) or workspace
    except OSError:
        git_dir = own_dir = workspace
    return [os.path.join(git_dir, d) for d in ('objects', 'refs', 'logs')] + [own_dir]


def cli_command(cli, model, workspace, rundir, team, resume=None, readonly=False, prompt='', effort=None):
    """argv for one unattended agent run with full tools, in the CLI's own sandbox, inside the worktree (its driver
    knows how). `resume` continues an earlier session of the same CLI (stateful roles); `readonly`: think-only runs."""
    exe = agents.executable(cli)
    if not exe:
        raise FileNotFoundError(agents.get(cli).EXECUTABLE)
    return agents.get(cli).command(exe, model, workspace, Path(rundir), team, resume, readonly, prompt,
                                   credential_paths(), git_write_paths(workspace), effort=effort)


def session_id(cli, rundir):
    """The CLI's own conversation id from its output, for stateful continuation."""
    try:
        out = (Path(rundir) / 'stdout.log').read_text(errors='replace')
    except OSError:
        return None
    from .agents.common import json_lines
    return next((sid for sid in (agents.get(cli).session_id(ev) for ev in json_lines(out)) if sid), None)


def parse_result(cli, rundir, exit_code):
    """(ok, final_text, error_text) from a finished CLI run. The error text never contains the agent's answer."""
    return agents.get(cli).result(Path(rundir), exit_code)


USAGE_TOTALS = ('input_tokens', 'output_tokens', 'cached_input_tokens', 'cache_read_input_tokens',
                'cache_creation_input_tokens')


def run_usage(cli, rundir):
    """Token counts of a finished run as the CLI reported them (for the card's metadata: who spent what)."""
    try:
        out = (Path(rundir) / 'stdout.log').read_text(errors='replace')
    except OSError:
        return {}
    from .agents.common import json_lines
    total = {}
    for ev in json_lines(out):
        for k, v in agents.get(cli).usage(ev).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                total[k] = total.get(k, 0) + v if k in USAGE_TOTALS else v
    return {k: v for k, v in total.items() if k in USAGE_TOTALS or k in ('num_turns', 'duration_ms')}


def worktrees_root(team):
    """Where the team's card worktrees live: the team folder, never the project folder."""
    return Path(team.get('worktrees') or Path(team.get('team_dir') or HOME / 'teams' / team['name']) / 'worktrees')


def ensure_worktree(team, cid):
    """The card's own git worktree <team>/worktrees/<card> on branch wt/<card> of the project (created from the
    project's current HEAD, or reused with its branch after a restart)."""
    root = worktrees_root(team); ws = root / cid
    if (ws / '.git').is_file():
        return str(ws)
    root.mkdir(parents=True, exist_ok=True)
    repo, branch = team['repo'], 'wt/' + cid
    git_run(repo, 'worktree', 'prune')
    listing = git(repo, 'worktree', 'list', '--porcelain', check=False)
    for block in listing.split('\n\n'):          # a card created the old way: Hermes put its worktree in the project
        lines = dict(l.split(' ', 1) for l in block.splitlines() if ' ' in l)
        if lines.get('branch') == 'refs/heads/' + branch and lines.get('worktree') != os.path.realpath(repo):
            git(repo, 'worktree', 'move', lines['worktree'], str(ws))
            return str(ws)
    if git(repo, 'rev-parse', '--verify', '--quiet', 'refs/heads/' + branch, check=False):
        git(repo, 'worktree', 'add', str(ws), branch)
    else:
        git(repo, 'worktree', 'add', '-b', branch, str(ws), 'HEAD')
    return str(ws)


def check_worktree(team, workspace):
    """The card's workspace must be one of the team's worktrees, still linked to the project repository."""
    repo = os.path.realpath(team['repo'])
    root = os.path.realpath(worktrees_root(team))
    ws = os.path.realpath(workspace)
    if not ws.startswith(root + os.sep):
        raise ValueError('workspace %s is not one of the team\'s worktrees (%s)' % (workspace, root))
    gitfile = Path(ws) / '.git'
    content = gitfile.read_text().strip() if gitfile.is_file() else ''
    admin = os.path.realpath(content.replace('gitdir:', '', 1).strip()) if content.startswith('gitdir:') else ''
    commondir = Path(admin, 'commondir').read_text().strip() if admin and Path(admin, 'commondir').is_file() else ''
    back = Path(admin, 'gitdir').read_text().strip() if admin and Path(admin, 'gitdir').is_file() else ''
    if not admin.startswith(os.path.join(repo, '.git', 'worktrees') + os.sep) or \
            os.path.realpath(os.path.join(admin, commondir)) != os.path.realpath(os.path.join(repo, '.git')) or \
            os.path.realpath(back) != os.path.realpath(gitfile):
        raise ValueError('worktree %s was re-pointed away from its repository' % workspace)


RECENT_WORK = re.compile(r'^## Recent work by @[^\n]*\n(?:(?!## )[^\n]*(?:\n|$))*', re.M)


def card_context(text):
    """The card context Hermes prints, made fit for a worker prompt. Hermes appends the assignee's recent work on
    OTHER cards: all lanes share a few assignees, so that is unrelated noise for a worker and, in a brainstorm,
    the other participants' answers. Very long contexts keep their beginning and end."""
    text = RECENT_WORK.sub('', text or '').strip()
    text = re.sub(r'^Workspace: .*\n?', '', text, flags=re.M)   # Hermes' own idea of it; the prompt names the real one
    raw = text.encode()
    if len(raw) > CARD_TEXT_BYTES:
        half = CARD_TEXT_BYTES // 2
        text = (raw[:half].decode('utf-8', 'ignore') + '\n\n[... %d bytes of the card context left out ...]\n\n'
                % (len(raw) - 2 * half) + raw[-half:].decode('utf-8', 'ignore'))
    return text


def think_prompt(team, card_text, memory=None, cli=None):
    """A think-only run: one brainstorm participant, or the synthesis of their answers."""
    parts = ['## Think-only task\nYou can read the project in the current directory and search the web; you change '
             'nothing and run no experiments. Work independently and say honestly what you are unsure of. Write your '
             'answer in %s.' % (team.get('internal_language') or 'English')]
    if cli in agents.DRIVERS and getattr(agents.get(cli), 'READONLY_WITHOUT_SHELL', False):
        parts[0] += (' Shell commands are refused in this mode: read files with your file viewing and search tools '
                     'only, never with a shell command.')
    if memory:
        parts.append('## Project memory (read-only)\n' + memory.strip())
    parts.append('## Task from the team Kanban board\n' + card_context(card_text))
    return '\n\n'.join(parts)


def build_prompt(team, card_text, role_texts, workspace, branch, merge_note, cli=None, notes=None, memory=None):
    parts = []
    if team.get('worker_context'):
        parts.append(team['worker_context'].strip())
    if team.get('gpu_section'):
        parts.append(team['gpu_section'])
    if team.get('services_section'):
        parts.append(team['services_section'])
    if team.get('browser_port'):
        parts.append('## Seeing web pages\nYou cannot start a browser yourself. To see a page — your own dev server or a '
                     'preview on 127.0.0.1/localhost, or an external site — run: python3 %s URL [--viewport 390x844] [--click SELECTOR] '
                     '[--fill SELECTOR=TEXT] [--press KEY] [--wait MS] --out shot.png — it prints the page text, console '
                     'errors and failed requests, and writes a screenshot that you can open with your image viewer. Check '
                     'mobile (390x844) and desktop (1440x900) when the task is about UI.'
                     % (Path(__file__).resolve().parents[1] / 'remote' / 'browser.py'))
    if memory:
        parts.append('## Project memory (read-only, maintained by the supervisor)\n' + memory.strip())
    for name, text in role_texts:
        parts.append('## Your role: %s\n%s' % (name, text.strip()))
    for name, text in (notes or {}).items():
        parts.append('## Your notes from earlier %s tasks\n%s\n\nEnd your report with a section "## Notes for future %s '
                     'tasks" holding what a later %s should know (keep it short; it replaces nothing, it is appended).'
                     % (name, text.strip() or '(none yet)', name, name))
    parts.append('## Task from the team Kanban board\n' + card_context(card_text))
    if cli in agents.DRIVERS and not agents.get(cli).CAN_COMMIT:
        git_rule = ('- Do not run git commit (your sandbox keeps .git read-only); your changes are committed on '
                    'this branch automatically when you finish. Never push and never change git remotes.')
    else:
        git_rule = '- Commit your work on this branch with clear messages. Never push and never change git remotes.'
    parts.append(
        '## Working rules\n'
        '- You are a full autonomous agent working in the git worktree %s on branch %s.%s\n'
        '- Do the task completely yourself: explore the code, edit files, run the commands, tests and experiments it needs.\n'
        '%s\n'
        '- Finish with a concise report for the supervisor (at most ~300 words): what you did, the evidence '
        '(commands/tests you ran and their actual results), what remains open, and recommendations. '
        'Do not claim anything you did not verify.\n'
        '- Write the report, notes, commit messages and code comments in %s.'
        % (workspace, branch, merge_note, git_rule, team.get('internal_language') or 'English'))
    return '\n\n'.join(parts) + '\n'


# ---------------------------------------------------------------- runner

class Runner:
    def __init__(self, hermes=None, config=None, clock=now):
        self.config = config or load_config()
        self.hermes = hermes or Hermes(self.config['hermes'], self.config.get('hermes_home'))
        self.clock = clock
        self.lock = threading.Lock()
        self.slots = {c: 0 for c in agents.DRIVERS}
        # cli -> epoch until which it is not used; survives restarts through the status file
        self.cooldown = {k: v for k, v in ((read_json(HOME / 'lanes.json', {}) or {}).get('cooldown') or {}).items()
                         if v > self.clock()}
        self.jobs = {}               # card id -> thread
        self.stopping = threading.Event()
        self.last_quota = 0.0
        self.board_state = {}
        self.broker = None
        self.preview_jobs = {}

    # -- availability ---------------------------------------------------
    def available(self, cli):
        settings = agents.configured(self.config).get(cli)
        if not settings or self.slots.get(cli, 0) >= settings['limit'] or not agents.executable(cli):
            return False
        if self.cooldown.get(cli, 0) > self.clock():
            return False
        if quota.below(cli, settings['reserve_percent'], now=self.clock()):
            return False   # the rest of this plan is left to the Supervisor
        return quota.exhausted_until(cli, now=self.clock()) is None

    def card_roles(self, team, card):
        roles = Team(team['name']).roles()
        return [(name, roles[name]) for name in card.get('skills') or [] if name in roles]

    def order(self, team, card, exclude=()):
        """CLI priority: explicit lane of the card, then the role's model priorities, then the team order."""
        preferred = LANES.get(card.get('assignee'))
        pinned = card_model(card)[0]
        role_models = [cli for _, r in self.card_roles(team, card) for cli, _ in r['models']]
        seq = [c for c in (preferred, pinned) if c] + role_models + list(team['order'])
        return [c for i, c in enumerate(seq) if c in agents.DRIVERS and c not in seq[:i] and c not in exclude]

    def model_candidates(self, team, roles, cli, card=None):
        """The models this card may use on this CLI, in order: the card's pinned model, else the roles' models for the
        CLI (e.g. claude:fable, claude:opus), else the team's model for it (None = the CLI's own default)."""
        pinned_cli, pinned_model = card_model(card or {})
        if pinned_cli == cli and pinned_model:
            return [pinned_model]
        default = (team.get('models') or {}).get(cli)
        listed = [m or default for _, r in roles for c, m in r['models'] if c == cli]
        out = [m for i, m in enumerate(listed or [default]) if m not in (listed or [default])[:i]]
        return out

    def model_cooling(self, cli, model):
        return bool(model) and self.cooldown.get(model_key(cli, model), 0) > self.clock()

    def model_for(self, team, roles, cli, card=None):
        """The first of the card's models on this CLI that is not on its own cooldown (a model-scoped usage limit,
        e.g. Fable's weekly one: then the next model of the list, e.g. Opus); None if all are."""
        return next((m for m in self.model_candidates(team, roles, cli, card) if not self.model_cooling(cli, m)), None)

    def usable(self, team, card, cli):
        cands = self.model_candidates(team, self.card_roles(team, card), cli, card)
        return any(not self.model_cooling(cli, m) for m in cands)

    def effort_for(self, team, roles):
        """Reasoning effort: the first role that sets one, else the team's (workers.effort), else the CLI's default."""
        return next((r['effort'] for _, r in roles if r.get('effort')), None) or team.get('effort')

    def acquire(self, team, card, exclude=()):
        with self.lock:
            for cli in self.order(team, card, exclude):
                if self.available(cli) and self.usable(team, card, cli):
                    self.slots[cli] += 1
                    return cli
        return None

    def release(self, cli):
        with self.lock:
            self.slots[cli] = max(0, self.slots[cli] - 1)

    def set_cooldown(self, cli, kind, model=None, err=''):
        """A usage limit pauses the whole CLI, unless it is the limit of one model only (Fable's weekly one): then
        only that model pauses and the card goes on with the next model of its list."""
        now = self.clock()
        key, until = cli, None
        if kind == 'quota':
            until = quota.exhausted_until(cli, now=now)
            if until is None and model:
                scoped = quota.model_exhausted_until(cli, model, now=now)
                if scoped or model_limit_named(model, err):
                    key, until = model_key(cli, model), scoped
        until = until or now + (1800 if kind == 'quota' else 300)
        with self.lock:
            self.cooldown[key] = max(self.cooldown.get(key, 0), until)
        self.log('%s on cooldown until %s (%s)', key, time.strftime('%d.%m %H:%M', time.localtime(until)), kind)

    def log(self, fmt, *args):
        print(time.strftime('%Y-%m-%d %H:%M:%S ') + (fmt % args), flush=True)

    # -- main loop ------------------------------------------------------
    def preview_cleanup(self, team):
        """Expire, restart or restore previews in the background: a restart may build for minutes."""
        busy = self.preview_jobs.get(team['name'])
        if busy and busy.is_alive():
            return

        def job():
            from . import containers, preview
            try:
                what = containers.ensure_services(team)
                if what:
                    self.log('services %s: %s', team['name'], what)
            except Exception as exc:
                self.log('services %s: %s', team['name'], exc)
            try:
                for what in preview.cleanup(team):
                    self.log('preview %s/%s', team['name'], what)
            except Exception as exc:
                self.log('preview cleanup %s: %s', team['name'], exc)
        self.preview_jobs[team['name']] = t = threading.Thread(target=job, daemon=True)
        t.start()

    def ensure_browser(self):
        """Keep the browser broker running when the host configures one (see remote/browser-broker.js)."""
        cfg = self.config.get('browser')
        if not cfg or (self.broker and self.broker.poll() is None) or not shutil.which('node'):
            return
        port = int(cfg.get('port', 41999))
        script = Path(__file__).resolve().parents[1] / 'remote' / 'browser-broker.js'
        headed, no_sandbox = bool(cfg.get('headed')), bool(cfg.get('no_sandbox'))
        # The code and the mode: a change of either restarts the broker.
        rev = hashlib.sha256(script.read_bytes() + json.dumps([headed, no_sandbox]).encode()).hexdigest()[:12]
        running = broker_health(port)    # one left from before a runner restart (it survives restarts) is used as is,
        if running is not None:          # unless its code or mode changed
            if running.get('rev') == rev:
                return
            stop_broker()
            self.log('browser broker restarted (code %s)', rev)
        env = {**os.environ, 'PLAYWRIGHT_DIR': os.path.expanduser(cfg.get('playwright_dir', '')),
               'BROWSER_CHANNEL': cfg.get('channel', 'chrome'),
               'BROWSER_BROKER_REV': rev, 'BROWSER_HEADED': '1' if headed else '',
               'BROWSER_NO_SANDBOX': '1' if no_sandbox else ''}
        argv = ['node', str(script), str(port)]
        if headed:              # a normal Chromium needs a display: a virtual one, for the broker's lifetime
            if not shutil.which('xvfb-run'):
                self.log('browser.headed needs xvfb-run (sudo apt install xvfb); broker not started')
                return
            argv = ['xvfb-run', '--auto-servernum', '--server-args=-screen 0 1920x1080x24'] + argv
        HOME.mkdir(parents=True, exist_ok=True)
        log = open(HOME / 'browser-broker.log', 'ab')
        self.broker = subprocess.Popen(argv, stdout=log, stderr=log, env=env,
                                       stdin=subprocess.DEVNULL, start_new_session=True)
        write_json(HOME / 'browser-broker.json', {'pgid': self.broker.pid})   # its own process group
        self.log('browser broker started on 127.0.0.1:%s%s', port, ' (headed, virtual display)' if headed else '')

    def tick(self):
        if self.stopping.is_set():
            return
        self.ensure_browser()
        if self.clock() - self.last_quota > self.config['quota_refresh_minutes'] * 60:
            self.last_quota = self.clock()
            threading.Thread(target=quota.refresh, daemon=True).start()
        for team in load_teams():
            try:
                cards = self.hermes.tasks(team['board'])
            except Exception as exc:
                self.log('team %s: cannot read board: %s', team['name'], exc); continue
            self.board_state[team['name']] = cards = [c for c in cards if c.get('status') != 'archived']
            self.preview_cleanup(team)
            self.archive_old_wakes(team, cards)
            session = read_json(session_path(team), {}) or {}
            self.watchdog(team, session, cards)
            session = read_json(session_path(team), {}) or {}
            if self.wind_down(team, session, cards):
                continue            # the board just changed: schedule from a fresh view next tick
            if session.get('paused') or (session.get('active') and self.clock() >= session.get('deadline', 1e18)):
                continue
            for card in sorted((c for c in cards if c.get('status') == 'ready' and c.get('assignee') in LANES),
                               key=lambda c: (-(c.get('priority') or 0), c.get('created_at') or 0)):
                if card['id'] in self.jobs:
                    continue
                cli = self.acquire(team, card, exclude=unsuitable(read_json(HOME / 'runs' / card['id'] / 'attempts.json', [])
                                                                  or []))
                if not cli:
                    continue
                try:
                    # Heartbeats do not extend a claim: cover every attempt this card may need.
                    ttl = (team['attempts'] + 3) * team['max_runtime_minutes'] * 60 + 3600
                    workspace = self.hermes.claim(team['board'], card['id'], ttl)
                except Exception as exc:
                    self.release(cli); self.log('claim %s failed: %s', card['id'], exc); continue
                if THINK not in (card.get('skills') or []):   # think-only cards read the project where it is
                    try:
                        workspace = ensure_worktree(team, card['id'])
                    except Exception as exc:
                        self.release(cli); self.runner_error(team, card['id'], exc); continue
                self.start(team, card, cli, workspace)
        self.write_status()

    def start(self, team, card, cli, workspace, adopt=None):
        t = threading.Thread(target=self.run_card, args=(team, card, cli, workspace, adopt), daemon=True,
                             name='card-' + card['id'])
        with self.lock:
            self.jobs[card['id']] = t
        t.start()

    def write_status(self):
        teams = {}
        for name, cards in self.board_state.items():
            counts = {}
            for c in cards:
                if c.get('assignee') == 'roster-watchdog':
                    continue
                counts[c.get('status')] = counts.get(c.get('status'), 0) + 1
            teams[name] = counts
        write_json(HOME / 'lanes.json', {'updated': self.clock(), 'slots': self.slots, 'teams': teams,
                                          'cooldown': {k: v for k, v in self.cooldown.items() if v > self.clock()},
                                          'jobs': self.job_ids()})

    def job_ids(self):
        with self.lock:
            return sorted(self.jobs)

    def recover(self):
        """After a restart: adopt CLI processes that are still running or finished while the runner was down (their
        result is read, not redone), return the other claims to ready."""
        for team in load_teams():
            try:
                running = [c for c in self.hermes.tasks(team['board'], 'running') if c.get('assignee') in LANES]
            except Exception as exc:
                self.log('recover %s: %s', team['name'], exc); continue
            for card in running:
                try:
                    job = read_json(HOME / 'runs' / card['id'] / 'current.json')
                    if job and (pid_alive(job.get('pgid')) or (Path(job.get('rundir', '/')) / 'exit_code').exists()):
                        with self.lock:
                            self.slots[job['cli']] += 1
                        self.log('adopting running %s (%s)', card['id'], job['cli'])
                        self.start(team, card, job['cli'], job['workspace'], adopt=job)
                    else:
                        self.hermes.kanban(team['board'], 'reclaim', card['id'], '--reason', 'lane runner restarted')
                        self.log('returned orphaned %s to ready', card['id'])
                except Exception as exc:  # one card must not stop the service from starting
                    self.log('recover %s: %s', card['id'], exc)

    def serve(self):
        try:
            self.recover()
        except Exception as exc:
            self.log('recover failed: %r', exc)
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception as exc:  # never let one bad tick stop the service
                self.log('tick failed: %r', exc)
            self.stopping.wait(self.config['poll_seconds'])

    # -- one card -------------------------------------------------------
    def run_card(self, team, card, cli, workspace, adopt=None):
        cid = card['id']
        held = {'cli': cli}   # the slot this thread holds right now; released whatever happens
        try:
            self._run_card(team, card, cli, workspace, adopt, held)
        except Exception as exc:
            self.log('card %s crashed in runner: %r', cid, exc)
            self.runner_error(team, cid, exc)
        finally:
            if held.get('cli'):
                self.release(held['cli'])
            with self.lock:
                self.jobs.pop(cid, None)

    def runner_error(self, team, cid, exc):
        """An error of the runner itself (Hermes or git failed, a bug), not of the agent. Hermes' reclaim resets its
        own failure count, so the runner keeps its own: the card goes back to ready once, then it is blocked."""
        base = HOME / 'runs' / cid
        history = record(base, {'cli': None, 'outcome': 'runner_error', 'error': repr(exc)[:500], 'at': self.clock()})
        errors = sum(1 for h in since_correction(history) if h['outcome'] == 'runner_error')
        try:
            if errors >= RUNNER_ERRORS:
                self.hermes.kanban(team['board'], 'block', cid, 'The lane runner itself failed on this card %d times; '
                                   'last error: %s. Logs: %s' % (errors, repr(exc)[:600], base), '--kind', 'capability')
            else:
                self.hermes.kanban(team['board'], 'reclaim', cid, '--reason', 'runner error: %s' % exc)
        except Exception as again:
            self.log('card %s: could not hand back after the error: %s', cid, again)

    def too_many_runs(self, team, cid, history):
        """Block a card that keeps coming back (usage limits, capacity, failures) instead of paying for it forever."""
        runs = [h for h in since_correction(history) if h['outcome'] in ('ok', 'failed', 'quota', 'capacity')]
        if len(runs) < team['max_runs']:
            return False
        self.hermes.kanban(team['board'], 'block', cid, 'Ran %d times without finishing (%s). Look at the logs in %s '
                           'and decide: split the task, change it, or unblock it to try again.'
                           % (len(runs), ', '.join('%s %s' % (h['cli'], h['outcome']) for h in runs[-8:]),
                              HOME / 'runs' / cid), '--kind', 'capability')
        self.log('blocked %s: %d runs', cid, len(runs))
        return True

    def _run_card(self, team, card, cli, workspace, adopt, held):
        board, cid = team['board'], card['id']
        if THINK in (card.get('skills') or []):
            return self._run_think(team, card, cli, workspace, adopt, held)
        try:
            check_worktree(team, workspace)
        except ValueError as exc:
            self.hermes.kanban(board, 'block', cid, 'Refused: %s. Worker cards run only in git worktrees of the project.'
                               % exc, '--kind', 'capability')
            return
        base = HOME / 'runs' / cid; base.mkdir(parents=True, exist_ok=True)
        done = read_json(base / 'result.json')
        if done and not adopt:  # the agent finished but completing the card failed: complete it, do not pay again
            first = read_json(base / 'start.json') or {}
            return self.finish(team, cid, done['cli'], workspace, first.get('start_sha', 'HEAD'), done['text'], base,
                               done.get('model'))
        history = read_json(base / 'attempts.json', []) or []
        if not adopt and self.too_many_runs(team, cid, history):
            return
        detail = self.hermes.show(board, cid)
        task = detail.get('task', detail)
        branch = git(workspace, 'rev-parse', '--abbrev-ref', 'HEAD')
        merge_note = self.merge_parents(workspace, detail, base)
        first = read_json(base / 'start.json')
        if not first:  # recorded after the parents' merge: the card's own work starts here
            first = {'start_sha': git(workspace, 'rev-parse', 'HEAD')}
            write_json(base / 'start.json', first)
        card_text = self.hermes.kanban(board, 'context', cid)
        roles = self.card_roles(team, task)
        stateful = [name for name, r in roles if r['session'] == 'stateful']
        notes_dir = Path(team.get('team_dir', '')) / 'memory' / 'roles'
        notes = {name: role_notes(notes_dir / (name + '.md')) for name in stateful}
        memory = Team(team['name']).memory_core()
        sessions = read_json(base / 'sessions.json', {}) or {}
        while True:
            resume = sessions.get(cli) if stateful and not adopt else None
            prompt = build_prompt(team, card_text, [(n, r['text']) for n, r in roles], workspace, branch, merge_note,
                                  cli, notes, memory)
            if resume:  # same CLI conversation: only what changed, the agent already has the rest
                prompt = ('The supervisor updated this task (new comments or instructions may be in the context below). '
                          'Continue your work in the same worktree.\n\n' + prompt)
            model = self.model_for(team, roles, cli, task)
            outcome, text, err = self.attempt(team, cid, cli, workspace, prompt, base, adopt, model=model, resume=resume,
                                              effort=self.effort_for(team, roles))
            adopt = None
            if outcome == 'detached':
                return  # service shutting down; the CLI keeps running and is adopted on restart
            history = record(base, {'cli': cli, 'outcome': outcome, 'at': self.clock()})
            self.release(cli); held['cli'] = None
            sid = session_id(cli, Path((read_json(base / 'last_run.json', {}) or {}).get('rundir', str(base))))
            if sid:
                sessions[cli] = sid; write_json(base / 'sessions.json', sessions)
            if outcome == 'cancelled':
                self.commit_leftovers(workspace, task.get('title', cid), 'stopped by the supervisor')
                self.log('%s stopped: the supervisor changed the card', cid)
                return
            if outcome == 'ok':
                write_json(base / 'result.json', {'cli': cli, 'model': model, 'text': text})
                for name in stateful:
                    self.save_notes(notes_dir, name, text)
                self.finish(team, cid, cli, workspace, first['start_sha'], text, base, model)
                return
            if outcome == 'stopped':
                self.commit_leftovers(workspace, task.get('title', cid), 'interrupted')
                self.hand_back_stopped(team, cid)
                return
            if self.too_many_runs(team, cid, history):
                self.commit_leftovers(workspace, task.get('title', cid), 'stopped after too many runs')
                return
            if outcome in ('quota', 'capacity', 'unsuitable'):
                if outcome != 'unsuitable':
                    self.set_cooldown(cli, outcome, model, err)
                nxt = self.acquire(team, task, exclude=unsuitable(history))
                held['cli'] = nxt
            else:
                failures = sum(1 for h in since_correction(history) if h['outcome'] == 'failed')
                if failures >= team['attempts']:
                    self.commit_leftovers(workspace, task.get('title', cid), 'failed attempt')
                    reason = '%s failed after %d attempts (%s). Last error: %s' % (
                        cid, failures, ', '.join(h['cli'] for h in since_correction(history) if h['cli']),
                        (err or '').strip()[-1500:])
                    self.hermes.kanban(board, 'block', cid, reason, '--kind', 'capability')
                    self.log('blocked %s', cid)
                    return
                nxt = self.acquire(team, task, exclude=(cli,) + unsuitable(history)) or \
                    self.acquire(team, task, exclude=unsuitable(history))
                held['cli'] = nxt
            if not nxt:
                self.commit_leftovers(workspace, task.get('title', cid), 'waiting for quota')
                self.hermes.kanban(board, 'reclaim', cid, '--reason', 'no agent CLI available (%s); retrying later' % outcome)
                self.log('%s back to ready: no CLI available', cid)
                return
            check_worktree(team, workspace)
            used = cli + (':' + model if model else '')
            self.log('%s: %s %s, continuing with %s', cid, used, outcome, nxt)
            self.hermes.kanban(board, 'comment', cid, '%s %s; continuing with %s in the same worktree' % (used, outcome, nxt),
                               '--author', 'lane-runner')
            cli = nxt

    def _run_think(self, team, card, cli, workspace, adopt, held):
        """A think-only card (brainstorm participant or synthesis): read-only in the project, no branch, no commits.
        It always completes, with an answer or with why there is none, so a synthesis waiting on it never stalls."""
        board, cid = team['board'], card['id']
        repo = os.path.realpath(team['repo'])
        if os.path.realpath(workspace) != repo:
            try:
                check_worktree(team, workspace)
            except ValueError as exc:
                self.hermes.kanban(board, 'block', cid, 'Refused: %s.' % exc, '--kind', 'capability')
                return
        base = HOME / 'runs' / cid; base.mkdir(parents=True, exist_ok=True)
        task = self.hermes.show(board, cid).get('task', card)
        context, memory = self.hermes.kanban(board, 'context', cid), Team(team['name']).memory_core()
        history = read_json(base / 'attempts.json', []) or []
        while True:
            prompt = think_prompt(team, context, memory, cli)
            model = self.model_for(team, [], cli, task)
            outcome, text, err = self.attempt(team, cid, cli, workspace, prompt, base, adopt, model=model, readonly=True,
                                              effort=team.get('effort'))
            adopt = None
            if outcome == 'detached':
                return
            self.release(cli); held['cli'] = None
            if outcome == 'cancelled':
                return
            if outcome == 'stopped':
                self.hand_back_stopped(team, cid)
                return
            if outcome == 'ok':
                answer = text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS] + '\n[truncated]'
                self.hermes.kanban(board, 'complete', cid, '--summary', '%s\n\n[%s%s]' % (answer, cli, ':' + model if model else ''),
                                   '--metadata', json.dumps({'agent': cli, 'model': model, 'log_dir': str(base), 'usage':
                                                             run_usage(cli, (read_json(base / 'last_run.json', {}) or {})
                                                                       .get('rundir', str(base)))}))
                self.log('completed think card %s with %s', cid, cli)
                return
            if outcome in ('quota', 'capacity'):
                self.set_cooldown(cli, outcome, model, err)
            history = record(base, {'cli': cli, 'outcome': outcome, 'at': self.clock(),
                                    'error': (err or '').strip()[-300:] if outcome == 'failed' else ''})
            tries = [h for h in history if h['outcome'] in ('failed', 'quota', 'capacity')]
            last_chance = len(tries) >= team['attempts'] + 1 or len(history) >= team['max_runs']
            nxt = None if last_chance else (self.acquire(team, task, exclude=(cli,) + unsuitable(history)) or
                                            self.acquire(team, task, exclude=unsuitable(history)))
            if not nxt:
                if outcome in ('quota', 'capacity', 'unsuitable') and not last_chance:
                    self.hermes.kanban(board, 'reclaim', cid, '--reason', 'no agent CLI available; retrying later')
                    return
                self.hermes.kanban(board, 'complete', cid, '--summary', 'No answer from this participant (%s).'
                                   % '; '.join('%s: %s' % (h['cli'], h.get('error') or h['outcome']) for h in history)[-800:])
                self.log('think card %s gave no answer', cid)
                return
            held['cli'] = cli = nxt

    def attempt(self, team, cid, cli, workspace, prompt, base, adopt=None, model=None, resume=None, readonly=False,
                effort=None):
        """Run (or keep watching) one CLI process. Returns (outcome, final_text, error_text)."""
        if adopt:
            rundir = Path(adopt['rundir']); pgid = adopt['pgid']; deadline = adopt['deadline']
            began = adopt.get('started', 0)
        elif self.stopping.is_set():
            return 'detached', '', ''   # shutting down: start nothing new; the claim returns to ready after restart
        else:
            rundir = base / ('%d-%s' % (int(self.clock() * 1000), cli)); rundir.mkdir(parents=True)
            write_json(base / 'last_run.json', {'rundir': str(rundir), 'cli': cli})
            on_stdin = agents.get(cli).PROMPT_ON_STDIN
            if not on_stdin and len(prompt.encode()) > ARG_PROMPT_BYTES:
                return 'unsuitable', '', 'the prompt (%d bytes) is too long for %s, which takes it as one argument' \
                    % (len(prompt.encode()), cli)
            try:
                argv = cli_command(cli, model, workspace, rundir, team, resume, readonly, prompt, effort)
            except FileNotFoundError:
                return 'failed', '', cli + ' CLI is not installed'
            (rundir / 'prompt.md').write_text(prompt)
            exitfile = rundir / 'exit_code'
            wrapper = ['/bin/sh', '-c', '"$@"; echo $? > "$0"', str(exitfile), *argv]
            with open(rundir / 'prompt.md', 'rb') as stdin, open(rundir / 'stdout.log', 'wb') as out, \
                    open(rundir / 'stderr.log', 'wb') as err:
                env = worker_env(cli, team)
                proc = subprocess.Popen(wrapper, cwd=workspace, stdin=stdin if on_stdin else subprocess.DEVNULL,
                                        stdout=out, stderr=err, start_new_session=True, env=env)
            pgid = proc.pid
            began = self.clock()
            deadline = began + team['max_runtime_minutes'] * 60
            write_json(base / 'current.json', {'cli': cli, 'pgid': pgid, 'rundir': str(rundir), 'deadline': deadline,
                                                'workspace': workspace, 'started': self.clock()})
            threading.Thread(target=proc.wait, daemon=True).start()  # reap when the child is ours
        last_beat = last_check = self.clock()
        reason = None
        while pid_alive(pgid):
            session = read_json(session_path(team), {}) or {}
            if self.clock() - last_check > team.get('status_check_seconds', 20):  # Supervisor may block/archive the card
                last_check = self.clock()
                try:
                    status = self.hermes.show(team['board'], cid).get('task', {}).get('status')
                except Exception:
                    status = 'running'
                if status not in ('running', None):
                    reason = 'cancelled'
            if reason:
                pass
            elif session.get('paused') or session_ended_after(session, began):
                reason = 'stopped'
            elif session.get('active') and self.clock() > session.get('deadline', 1e18) + team['deadline_grace_minutes'] * 60:
                reason = 'stopped'
            elif self.clock() > deadline:
                reason = 'timeout'
            elif self.stopping.is_set():
                return 'detached', '', ''
            if reason:
                kill_group(pgid)
                break
            if self.clock() - last_beat > 300:
                last_beat = self.clock()
                try:
                    self.hermes.kanban(team['board'], 'heartbeat', cid, '--note', '%s working' % cli)
                except Exception:
                    pass
            time.sleep(2)
        kill_group(pgid, grace=3)  # leftovers in the CLI's process group
        (base / 'current.json').unlink(missing_ok=True)
        if reason in ('stopped', 'cancelled'):
            return reason, '', ''
        try:
            code = int((rundir / 'exit_code').read_text().strip())
        except (OSError, ValueError):
            code = -1
        ok, text, err = parse_result(cli, rundir, code)
        if ok and reason is None:
            return 'ok', text, ''
        if reason == 'timeout':
            return 'failed', text, 'timed out after %d minutes. %s' % (team['max_runtime_minutes'], err[-1000:])
        kind = quota.classify_failure(err)
        return (kind or 'failed'), text, err

    def merge_parents(self, workspace, detail, base):
        """Bring each parent's branch into this worktree so dependent work builds on it. The note for the agent is
        kept in runs/<card>/merge.json: a later attempt finds the branches merged already but needs the same note."""
        saved = read_json(Path(base) / 'merge.json', {}) or {}
        merged, conflicts = list(saved.get('merged') or []), list(saved.get('conflicts') or [])
        for parent in detail.get('parents') or []:
            pid = parent.get('id') if isinstance(parent, dict) else parent
            br = 'wt/' + pid
            if br in merged + conflicts or not git(workspace, 'rev-parse', '--verify', '--quiet', br, check=False):
                continue
            if unmerged(workspace):  # an earlier merge is still unresolved: git would refuse the next one
                conflicts.append(br); continue
            r = git_run(workspace, *RUNNER_IDENTITY, 'merge', '--no-edit', br)
            (conflicts if r.returncode else merged).append(br)
        write_json(Path(base) / 'merge.json', {'merged': merged, 'conflicts': conflicts})
        note = ''
        if merged:
            note += ' The branches of its parent tasks (%s) are merged into it.' % ', '.join(merged)
        if conflicts:
            note += (' Merging %s produced conflicts (or could not start while one was unresolved): resolve them '
                     'first, then merge the rest and commit.' % ', '.join(conflicts))
        return note

    def save_notes(self, notes_dir, role, text):
        m = re.search(r'#+\s*Notes for future %s tasks\s*\n(.*)' % re.escape(role), text, re.S | re.I)
        if m and m.group(1).strip():
            notes_dir.mkdir(parents=True, exist_ok=True)
            with open(notes_dir / (role + '.md'), 'a') as f:
                f.write('\n<!-- %s -->\n%s\n' % (time.strftime('%Y-%m-%d %H:%M'), m.group(1).strip()[:3000]))

    def commit_leftovers(self, workspace, title, why):
        try:
            if unmerged(workspace):  # never commit conflict markers: the next attempt (or the supervisor) resolves them
                self.log('not saving leftovers in %s: unresolved merge conflicts', workspace)
                return
            if git(workspace, 'status', '--porcelain'):
                git(workspace, 'add', '-A')
                git(workspace, *RUNNER_IDENTITY, 'commit', '--no-verify', '-qm',
                    '%s\n\n[agent-roster lane runner: %s]' % (title, why))
        except RuntimeError as exc:
            self.log('could not save leftovers in %s: %s', workspace, exc)

    def finish(self, team, cid, cli, workspace, start_sha, text, base, model=None):
        check_worktree(team, workspace)
        task = self.hermes.show(team['board'], cid).get('task', {})
        headline = next((l.strip(' #*') for l in text.splitlines() if l.strip()), '')
        headline = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', headline).replace('`', '')[:72]   # markdown links: text only
        self.commit_leftovers(workspace, '%s: %s' % (task.get('title', cid)[:50], headline), 'end of %s run' % cli)
        commits = git(workspace, 'log', '--oneline', '%s..HEAD' % start_sha, check=False).splitlines()
        files = git(workspace, 'diff', '--name-only', start_sha, 'HEAD', check=False).splitlines()
        branch = git(workspace, 'rev-parse', '--abbrev-ref', 'HEAD')
        rundir = (read_json(Path(base) / 'last_run.json', {}) or {}).get('rundir', str(base))
        meta = {'agent': cli, 'model': model, 'branch': branch, 'commits': len(commits), 'changed_files': files[:50],
                'log_dir': str(base), 'usage': run_usage(cli, rundir)}
        summary = text if len(text) <= SUMMARY_CHARS else text[:SUMMARY_CHARS] + '\n[report truncated; full text in %s]' % base
        summary += '\n\n[%s%s · branch %s · %d commits · %d files changed]' % (
            cli, ':' + model if model else '', branch, len(commits), len(files))
        self.hermes.kanban(team['board'], 'complete', cid, '--summary', summary, '--metadata', json.dumps(meta))
        (Path(base) / 'result.json').unlink(missing_ok=True)
        self.log('completed %s with %s (%d commits)', cid, cli, len(commits))

    def hand_back_stopped(self, team, cid):
        """A run stopped by the work session: back to ready while the session is paused or over its deadline (it goes
        on after resume or extend); blocked when the session was finished, so it does not start again by itself."""
        session = read_json(session_path(team), {}) or {}
        if session.get('finished') and not session.get('active'):
            Team(team['name']).note_self_block(cid)
            self.hermes.kanban(team['board'], 'block', cid, 'The work session was finished; this task was stopped. '
                               'Unblock it to run it again.')
        else:
            self.hermes.kanban(team['board'], 'reclaim', cid, '--reason', 'work session paused or past its deadline')

    def wind_down(self, team, session, cards):
        """Once after a work session was finished (by the Supervisor, the owner's /work stop or the deadline): the
        tasks it left ready are blocked, so nothing starts by itself afterwards. Running ones stop on their own."""
        if session.get('active') or not session.get('finished') or session.get('wound_down') == session['finished']:
            return False
        me = Team(team['name'])
        for c in cards:
            # Only ready ones: a todo card waits for its parents, which are stopped and blocked themselves.
            if c.get('assignee') in LANES and c.get('status') == 'ready' and \
                    (c.get('created_at') or 0) <= session['finished']:
                try:
                    me.note_self_block(c['id'])
                    self.hermes.kanban(team['board'], 'block', c['id'], 'The work session was finished before this task '
                                       'started. Unblock it to run it.')
                except Exception as exc:
                    self.log('wind down %s: %s', c['id'], exc)
        update_session(team, wound_down=session['finished'])
        return True

    def tell_owner(self, team, key, *args):
        """A short notice in the owner's language, sent without any model."""
        from . import backup
        from .state import notice
        try:
            backup.deliver(Team(team['name']), notice(team, key) % args if args else notice(team, key))
        except Exception as exc:
            self.log('notice to the owner of %s failed: %s', team['name'], exc)

    # -- watchdog -------------------------------------------------------
    def watchdog(self, team, session, cards):
        if not session.get('active') or session.get('paused'):
            return
        t = self.clock()
        cards = [c for c in cards if c.get('assignee') != 'roster-watchdog']
        busy = any(c.get('status') in ('ready', 'running', 'review') for c in cards)  # todo behind a blocked card is not progress
        if t >= session.get('deadline', 1e18):
            if not session.get('deadline_announced'):
                update_session(team, deadline_announced=t)
                self.wake(team, session, 'Work session deadline reached. Do not start new tasks. Collect the results, '
                          'send the owner a final report (what was achieved, evidence, open problems, branches), '
                          'then call work_session(action="finish"). Unfinished tasks are stopped in %d minutes.'
                          % team['auto_finish_minutes'])
                self.tell_owner(team, 'deadline')
            elif t >= session['deadline'] + team['auto_finish_minutes'] * 60:
                from . import backup
                backup.session_action(Team(team['name']), 'finish', None,
                                      'finished automatically %d minutes after the deadline' % team['auto_finish_minutes'])
                Team(team['name']).journal('roster', 'work session finished automatically after the deadline')
                self.tell_owner(team, 'auto_finished')
            return
        left = int((session['deadline'] - t) / 60)
        if session.get('quiet_until'):
            if t < session['quiet_until']:
                return          # the Supervisor is waiting on purpose (long GPU runs): no idle reminders, no pause
            update_session(team, quiet_until=None, last_wake=t, idle_wakes=0)
            self.wake(team, session, 'The wait you asked for is over (%s). %d min left until the deadline: check the '
                      'results and continue.' % (session.get('quiet_reason') or 'no reason given', left))
            return
        if busy:
            if session.get('idle_wakes'):
                update_session(team, idle_wakes=0)
        elif t - max(session.get('last_wake', 0), session.get('started', 0), last_activity(cards)) > team['idle_wake_minutes'] * 60:
            n = session.get('idle_wakes', 0) + 1
            if n > team['max_idle_wakes']:
                update_session(team, paused=True, paused_reason='supervisor idle')
                self.wake(team, session, 'The work session was paused: the board stayed idle after %d reminders. '
                          'Tell the owner what is needed to continue.' % team['max_idle_wakes'])
                self.tell_owner(team, 'paused_idle')
                return
            update_session(team, idle_wakes=n, last_wake=t)
            self.wake(team, session, 'Work session: %d min left until the deadline and no task is queued or running. '
                      'Continue toward the goal: review the latest results and dispatch the next tasks. If the goal is '
                      'achieved or objectively cannot be achieved, report to the owner and call '
                      'work_session(action="finish").' % left)
            return
        if t - session.get('last_report', session.get('started', t)) > team['report_every_minutes'] * 60:
            update_session(team, last_report=t)
            self.wake(team, session, 'Time for a short progress report to the owner (%d min left): results so far, '
                      'what is running, next steps, anything you need from them.' % left)

    def backup_turn(self, team, message):
        _backup(team['name'], message)  # queued; one backup turn at a time per team across processes

    def archive_old_wakes(self, team, cards):
        for c in cards:
            if c.get('assignee') == 'roster-watchdog' and c.get('status') == 'done' and \
                    self.clock() - (c.get('completed_at') or self.clock()) > 600:
                try:
                    self.hermes.kanban(team['board'], 'archive', c['id'])
                except Exception:
                    pass

    def wake(self, team, session, message):
        """Turn a message into a Supervisor turn: a Kanban card completed with a `wake` subscription.
        While the Supervisor's agent is unavailable the backup Supervisor takes the turn instead."""
        if Team(team['name']).supervisor_down_until():
            return self.backup_turn(team, message)
        target = session.get('notify') or {}
        board = team['board']
        try:
            card = json.loads(self.hermes.kanban(board, 'create', 'Work session: ' + message[:60], '--body', message,
                                                 '--assignee', 'roster-watchdog', '--json'))
            cid = card.get('id') or card.get('task', {}).get('id')
            if target.get('platform') and target.get('chat_id'):
                args = ['notify-subscribe', cid, '--platform', target['platform'], '--chat-id', str(target['chat_id']),
                        '--delivery-mode', 'wake']
                for key, flag in (('thread_id', '--thread-id'), ('chat_type', '--chat-type'), ('user_id', '--user-id'),
                                  ('profile', '--notifier-profile')):
                    if target.get(key):
                        args += [flag, str(target[key])]
                self.hermes.kanban(board, *args)
            self.hermes.kanban(board, 'complete', cid, '--summary', message)
        except Exception as exc:
            self.log('wake %s failed: %s', team['name'], exc)


def _backup(team_name, message):
    from . import backup
    backup.submit(Team(team_name), message, 'event')


def stop_broker():
    """Stop the running broker with everything it started (xvfb-run, the virtual display, Chromium): its process
    group. A broker from an older runner, without a recorded group, is found by its command line."""
    pgid = (read_json(HOME / 'browser-broker.json', {}) or {}).get('pgid')
    if pgid and pid_alive(pgid):
        kill_group(pgid, grace=5)
    else:                        # only the node process running our broker, never e.g. an editor on the file
        subprocess.run(['pkill', '-u', str(os.getuid()), '-f', r'^(\S*/)?node \S*/remote/browser-broker\.js( |$)'],
                       capture_output=True)
        time.sleep(1)
    (HOME / 'browser-broker.json').unlink(missing_ok=True)


def broker_health(port):
    """What the running browser broker reports ({"sites": [...]}), or None if none answers."""
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/health' % port, timeout=3) as r:
            body = r.read()
    except OSError:
        return None
    try:
        data = json.loads(body or b'{}')
    except ValueError:
        return {}                        # an older broker ("ok"): running, without the list of sites
    return data if isinstance(data, dict) else {}


def session_ended_after(session, began):
    """The work session was finished after this run began: the run stops."""
    return bool(session.get('finished')) and not session.get('active') and session['finished'] >= (began or 0)


def last_activity(cards):
    stamps = [c.get(k) or 0 for c in cards for k in ('completed_at', 'updated_at', 'started_at', 'created_at')]
    stamps = [s for s in stamps if isinstance(s, (int, float))]
    return max(stamps) if stamps else 0


def pid_alive(pgid):
    if not pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def kill_group(pgid, grace=15):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        end = time.monotonic() + grace
        while time.monotonic() < end and pid_alive(pgid):
            time.sleep(0.2)
        if not pid_alive(pgid):
            return


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent-roster lanes', description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--once', action='store_true', help='one scheduling pass (tests, cron)')
    a = p.parse_args(argv)
    runner = Runner()
    signal.signal(signal.SIGTERM, lambda *_: runner.stopping.set())
    if a.once:
        runner.recover(); runner.tick(); return 0
    runner.serve()
    return 0


if __name__ == '__main__':
    sys.exit(main())
