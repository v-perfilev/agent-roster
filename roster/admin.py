"""Setting up a team: `agent-roster init`, `role`, `bot` (GPU machines: roster/gpu.py)."""
from __future__ import annotations

import getpass
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from . import quota
from .install import ROOT, hermes_root
from .state import read_json

NAME = re.compile(r'[a-z0-9][a-z0-9-]*\Z')
ROLES = ROOT / 'templates' / 'roles'          # the role library; a new team starts with CORE_ROLES
CORE_ROLES = ('developer', 'tester', 'critic')


def git(cwd, *args):
    ident = [] if subprocess.run(['git', 'config', 'user.email'], cwd=cwd, capture_output=True).stdout.strip() else \
        ['-c', 'user.name=agent-roster', '-c', 'user.email=agent-roster@localhost']
    return subprocess.run(['git', *ident, *args], cwd=cwd, check=True, capture_output=True, text=True)


def init(project_name, project_path=None, agents_name=None, agents_path=None, install=True):
    """A project and its team as sibling folders. Missing folders are created: an empty project repository and a
    minimal team configuration; existing ones are used as they are and never overwritten."""
    if not NAME.fullmatch(project_name or ''):
        raise ValueError('project name: lowercase letters, digits and hyphens (e.g. myproject)')
    here = Path.cwd().resolve()
    if here == ROOT or ROOT in here.parents:   # run from inside the harness checkout: projects go next to it
        here = ROOT.parent
    project = Path(project_path).expanduser().resolve() if project_path else here / project_name
    agents = Path(agents_path).expanduser().resolve() if agents_path else \
        project.parent / (agents_name or project_name + '-agents')
    if project == agents or project in agents.parents or agents in project.parents:
        raise ValueError('the project and its team must be separate folders, not nested')
    done = []

    if not project.exists() or not any(project.iterdir()):
        project.mkdir(parents=True, exist_ok=True)
        git(project, 'init', '-q')
        done.append('created an empty project repository %s' % project)
    elif not (project / '.git').exists():
        raise ValueError('%s exists but is not a git repository (clone the project there, or git init it)' % project)
    if subprocess.run(['git', 'rev-parse', '--verify', '-q', 'HEAD'], cwd=project, capture_output=True).returncode:
        git(project, 'commit', '-q', '--allow-empty', '-m', 'Initial commit')  # worktrees need a first commit
        done.append('made a first (empty) commit in %s' % project)

    if (agents / 'team.json').exists():
        cfg = json.loads((agents / 'team.json').read_text())
        if (agents / cfg.get('project', '')).resolve() != project:
            raise ValueError('%s already belongs to another project (%s)' % (agents, cfg.get('project')))
        done.append('kept the existing team configuration %s' % agents)
    elif agents.exists() and any(agents.iterdir()):
        raise ValueError('%s exists, is not empty and has no team.json' % agents)
    else:
        shutil.copytree(ROOT / 'templates' / 'team', agents, dirs_exist_ok=True)
        (agents / 'roles').mkdir(exist_ok=True)
        for r in CORE_ROLES:
            shutil.copy(ROLES / ('%s.md' % r), agents / 'roles' / ('%s.md' % r))
        cfg = json.loads((agents / 'team.json').read_text())
        cfg.update(name=project_name, description='Agent team for %s' % project_name,
                   project=os.path.relpath(project, agents))
        # No "order": the team uses this host's agent CLIs (config.json "agents"), also ones added later.
        (agents / 'team.json').write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + '\n')
        if not (agents / '.git').exists():
            git(agents, 'init', '-q')
        git(agents, 'add', '-A'); git(agents, 'commit', '-q', '-m', 'Agent team for %s' % project_name)
        done.append('created a minimal team configuration %s (roles: developer, tester, critic)' % agents)

    if install:
        from .install import install as install_team
        install_team(agents)
        done.append('registered team "%s" with Hermes (profile, Kanban board, project guard)' % cfg['name'])
    team = cfg['name']
    return {'team': team, 'project': str(project), 'agents': str(agents), 'done': done,
            'next': ['agent-roster bot %s            Telegram bot (asks for the token)' % team,
                     'agent-roster gpu %s ssh ...    GPU machine(s), if the project needs them' % team,
                     'edit %s: team.json, SOUL.md, worker.md, roles/ (more roles to copy: %s)' % (agents, ROLES),
                     'agent-roster reconfigure %s    after every change to the team folder' % team]}


def team_registry(team):
    reg = read_json(quota.HOME / 'teams' / ('%s.json' % team))
    if not reg:
        raise ValueError('no team "%s" on this host (agent-roster init %s)' % (team, team))
    return reg


def reconfigure(team):
    """Apply the team folder (team.json, SOUL.md, worker.md, roles/) to its Hermes profile. TEAM is the team's name
    or its folder (a folder also registers a team this host does not know yet, e.g. on a new server)."""
    path = Path(team).expanduser()
    if (path / 'team.json').exists():
        team_dir = path.resolve()
    else:
        team_dir = Path(team_registry(team)['team_dir'])
    from .install import install as install_team
    out = install_team(team_dir)
    from .state import Team
    roles = Team(out['team']).roles()
    lines = ['Team %s reconfigured from %s. Roles: %s.' % (out['team'], team_dir, ', '.join(sorted(roles)) or 'none'),
             'Project %s: %s.' % (out.get('repo'), out.get('git'))]
    lines += ['warning: role %s: %s' % (name, w) for name, r in sorted(roles.items()) for w in r.get('warnings', [])]
    return '\n'.join(lines)


def bot(team, owner=None, token=None):
    """Connect the team's Telegram bot: token (asked without echo), owner's numeric Telegram id."""
    reg = team_registry(team)
    env_path = hermes_root() / 'profiles' / reg.get('profile', team) / '.env'
    token = (token or getpass.getpass('Bot token from @BotFather (not shown): ')).strip()
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]{30,}', token):
        raise ValueError('that does not look like a bot token (123456:ABC...)')
    try:
        with urllib.request.urlopen('https://api.telegram.org/bot%s/getMe' % token, timeout=20) as r:
            me = json.loads(r.read())['result']
    except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
        raise ValueError('Telegram did not accept the token (%s)' % exc.__class__.__name__)
    for other in (hermes_root() / 'profiles').glob('*/.env'):
        if other != env_path and token in other.read_text():
            raise ValueError('this bot already belongs to profile %s: every team needs its own bot' % other.parent.name)
    owner = (owner or input('Your numeric Telegram id (ask @userinfobot): ')).strip()
    if not re.fullmatch(r'\d{3,15}', owner):
        raise ValueError('the Telegram id is a number')
    lines = [l for l in (env_path.read_text().splitlines() if env_path.exists() else [])
             if not l.startswith(('TELEGRAM_BOT_TOKEN=', 'TELEGRAM_ALLOWED_USERS='))]
    lines += ['TELEGRAM_BOT_TOKEN=' + token, 'TELEGRAM_ALLOWED_USERS=' + owner]
    env_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        f.write('\n'.join(lines) + '\n')
    os.chmod(env_path, 0o600)
    r = subprocess.run(['hermes', 'gateway', 'restart'], capture_output=True, text=True, timeout=180)
    return ('Team %s talks through @%s now (only Telegram id %s may use it).%s\nNow open @%s in Telegram and send it '
            'one message (e.g. "hi"): until then the team does not know your chat and cannot report to you.') % (
        team, me.get('username'), owner, '' if r.returncode == 0 else
        ' Restart the gateway yourself: hermes gateway restart (%s)' % (r.stderr or r.stdout).strip()[-200:],
        me.get('username'))


def status(refresh=False):
    """Readable state of the host: lane runner, each team's session, board and GPU machines, subscription quota."""
    import time
    from . import gpu, lanes
    if refresh:
        quota.refresh()
    runner = read_json(quota.HOME / 'lanes.json', {}) or {}
    age = time.time() - runner.get('updated', 0)
    lines = ['Lane runner: %s' % ('running' if age < 300 else 'NOT RUNNING (systemctl --user status agent-roster-lanes)')]
    cool = {k: v for k, v in (runner.get('cooldown') or {}).items() if v > time.time()}
    if cool:
        lines.append('  cooling down: ' + ', '.join('%s until %s' % (k, time.strftime('%H:%M', time.localtime(v)))
                                                     for k, v in cool.items()))
    for t in lanes.load_teams():
        s = read_json(lanes.session_path(t), {}) or {}
        board = ', '.join('%s %d' % kv for kv in sorted(((runner.get('teams') or {}).get(t['name']) or {}).items())
                          if kv[0] != 'archived') or 'empty'
        if s.get('active'):
            left = s.get('deadline', 0) - time.time()
            session = 'work session%s, %s, goal: %s' % (' PAUSED' if s.get('paused') else '',
                                                       '%dh%02dm left' % (left // 3600, left % 3600 // 60) if left > 0
                                                       else 'past its deadline', (s.get('goal') or '')[:80])
        elif s.get('paused'):
            session = 'all work PAUSED (/work resume)'
        else:
            session = 'no work session'
        from .state import Team
        chat = '' if Team(t['name']).notify_target().get('chat_id') else \
            '; owner chat unknown: write the team\'s bot one message'
        lines.append('Team %s: %s; board: %s%s%s' % (t['name'], session, board,
                                                     ('; GPU: ' + gpu.summary(t['name'])) if gpu.machines(t['name']) else '',
                                                     chat))
    lines += ['Quota:', quota.summary()]
    return '\n'.join(lines)

