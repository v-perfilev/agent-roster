"""Install or update a team from its own repository as Hermes profile(s).

A team repository (kept separate from the product repository) contains:
  team.json      name, project path, supervisor model, worker CLI order/models, session settings
  SOUL.md        Supervisor persona, domain and workflow of this team
  worker.md      context given to every worker CLI (project conventions, how to test, GPU usage ...)
  roles/*.md     role instructions; the first line is the one-line description shown to the Supervisor
  skills/        optional Hermes skills for the Supervisor

`install` renders a Hermes profile distribution from it (SOUL.md = team SOUL + roster + harness protocol,
config.yaml with absolute paths) and installs/updates it with `hermes profile install|update`, which keeps
the profile's own data (.env with the bot token, memories, sessions) untouched. It also links the plugins,
creates the Kanban board and prepares the product repository with local-only git settings.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

from . import agents, quota

ROOT = Path(__file__).resolve().parents[1]
HOME = quota.HOME
AUX_TASKS = ('compression', 'vision', 'approval', 'review', 'title_generation', 'goal_judge', 'curator', 'monitor',
             'memory_query_rewrite', 'kanban_decomposer', 'triage_specifier', 'profile_describer', 'mcp')
# No terminal and no code execution for the Supervisor: it coordinates; every command runs in a sandboxed worker.
# This also makes git_push its only push path. No `clarify` either: it blocks the session until the owner answers,
# which stalls autonomous work; the Supervisor asks in plain text alongside its results.
TOOLSETS = ['web', 'file', 'skills', 'todo', 'kanban', 'memory', 'session_search', 'roster']
MEMORY_TEMPLATE = '''# Project memory

Maintained by the Supervisor (project_memory tool); read by workers and by the backup Supervisor.
Keep "Core" short and current: it is shown in every Supervisor turn and to every worker.

## Core

## Decisions

## Log
'''
HERMES_UI_LANGUAGES = {'en', 'zh', 'zh-hant', 'ja', 'de', 'es', 'fr', 'tr', 'uk', 'af', 'ko', 'it', 'ga', 'pt', 'ru', 'hu'}
HOOK_MARK = '# agent-roster pre-push guard'
OLD_HOOK_MARK = '# agent-harness pre-push guard'    # the project's earlier name: such a hook is ours too
PRE_PUSH = HOOK_MARK + '''
# Pushes from agent worktrees need a one-time ticket issued by the git_push tool, which the Supervisor may only use
# after the owner explicitly asked for a push. Your own pushes are not affected.
top=$(git rev-parse --show-toplevel 2>/dev/null)
case "$top" in "$AGENT_TREES"/*|*/.worktrees/*) ;; *) [ -z "$ROSTER_PUSH_TICKET" ] && exit 0 ;; esac
dir="${AGENT_ROSTER_HOME:-$HOME/.agent-roster}/push-tickets"
if [ -n "$ROSTER_PUSH_TICKET" ] && [ -f "$dir/$ROSTER_PUSH_TICKET" ]; then exit 0; fi
echo "agent-roster: push from an agent worktree refused; ask the Supervisor to push on your explicit instruction." >&2
exit 1
'''


def hermes(*args, check=True):
    r = subprocess.run(['hermes', *args], capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL)
    if check and r.returncode:
        raise RuntimeError('hermes %s failed: %s' % (' '.join(args[:3]), (r.stderr or r.stdout)[-1500:]))
    return r.stdout


def hermes_root():
    env = os.environ.get('HERMES_HOME')
    return Path(env).expanduser() if env else Path.home() / '.hermes'


def git(repo, *args):
    return subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def load_team(team_dir):
    team_dir = Path(team_dir).expanduser().resolve()
    cfg = json.loads((team_dir / 'team.json').read_text())
    name = cfg['name']
    if not name.replace('-', '').isalnum() or name != name.lower():
        raise ValueError('team name must be lowercase letters, digits and hyphens')
    repo = (team_dir / cfg['project']).resolve() if not os.path.isabs(cfg['project']) else Path(cfg['project'])
    if not (repo / '.git').exists():
        raise ValueError('project is not a git repository: %s' % repo)
    return team_dir, cfg, repo


def roster(team_dir):
    from .state import parse_role
    lines = []
    for f in sorted((team_dir / 'roles').glob('*.md')):
        r = parse_role(f.read_text())
        host = set(agents.names())       # a role may list CLIs this host does not have: they are skipped
        models = [c + (':' + m if m else '') for c, m in r['models'] if c in host]
        extra = ' (models: %s)' % ', '.join(models) if models else ''
        extra += '; effort %s' % r['effort'] if r.get('effort') else ''
        extra += '; stateful — keeps its own notes and conversation' if r['session'] == 'stateful' else ''
        lines.append('- `%s`: %s%s' % (f.stem, r['description'], extra))
    return '\n'.join(lines) or '- (no predefined roles; describe the role in each card)'


def yaml_scalar(v):
    return json.dumps(v, ensure_ascii=False)


def hermes_config_version(default=56):
    """Schema version of the installed Hermes, so it does not treat our config as an unmigratable legacy file."""
    import re
    try:
        out = subprocess.run(['hermes', '--version'], capture_output=True, text=True, timeout=60).stdout
        src = Path(re.search(r'Install directory:\s*(\S+)', out).group(1)) / 'hermes_cli' / 'config_defaults.py'
        return int(re.search(r'"_config_version":\s*(\d+)', src.read_text()).group(1))
    except (OSError, AttributeError, ValueError, subprocess.SubprocessError):
        return default


def supervisor_provider():
    """The Hermes provider plugin of the agent the Supervisor runs on (roster/agents)."""
    name = agents.supervisor()
    if not name:
        raise ValueError('the Supervisor runs on %s: add it to "agents" in %s' % (
            ' or '.join(agents.supervisor_capable()), HOME / 'config.json'))
    return agents.get(name)


def render_config(cfg, repo, config_version=None):
    sup = cfg.get('supervisor', {})
    provider = supervisor_provider().HERMES_PROVIDER
    model, fallbacks = sup.get('model'), sup.get('fallback_models', [])
    if not model:
        raise ValueError('team.json: supervisor.model is missing (a model of the Supervisor\'s agent, e.g. "opus")')
    route = ('  provider: %s\n  base_url: process://%s\n  api_mode: chat_completions\n' % (provider, provider))
    out = ['# Rendered by agent-roster from team.json; edit the team repository, not this file.',
           '_config_version: %d' % (config_version or hermes_config_version()),
           'model:', '  default: %s' % yaml_scalar(model), route.rstrip('\n'), 'fallback_providers:']
    for m in fallbacks:
        out.append('  - provider: %s\n    model: %s\n    base_url: process://%s\n    api_mode: chat_completions'
                   % (provider, yaml_scalar(m), provider))
    if not fallbacks:
        out[-1] = 'fallback_providers: []'
    for extra in sup.get('extra_fallback_providers', []):  # another Hermes provider, after the owner's review
        out.append('  - ' + '\n    '.join('%s: %s' % (k, yaml_scalar(v)) for k, v in extra.items()))
    out.append('auxiliary:')
    for task in AUX_TASKS:
        out.append('  %s:\n    provider: main' % task)
    out.append('  background_review:\n    enabled: false')  # a full replay of the conversation after turns
    out += ['auth:', '  adopt_external_logins: false',
            'plugins:', '  enabled:', '    - agent-roster', '  entries:', '    %s:' % provider,
            '      settings:', '        extra_usage: stop',
            '        max_concurrent: %d' % int(sup.get('max_concurrent', 2)),
            'terminal:', '  backend: local', '  cwd: %s' % yaml_scalar(str(repo)),
            'approvals:', '  deny:'] + ['    - %s' % yaml_scalar(p) for p in
                                        ('*git*push*', '*gh pr create*', '*git remote add*', '*git remote set-url*')]
    tools = cfg.get('toolsets', TOOLSETS)
    out += ['platform_toolsets:'] + ['  %s: [%s]' % (p, ', '.join(tools)) for p in ('telegram', 'cli')]
    owner_code = ((cfg.get('language') or {}).get('owner') or 'en').lower()
    if owner_code in HERMES_UI_LANGUAGES:  # Hermes' own static messages (notices, approvals) in the owner's language
        out += ['display:', '  language: %s' % owner_code]
    # The Supervisor's conversation lives for weeks and every turn replays it: compact long before the 1M window
    # (Hermes' default ratio would wait for ~500K tokens), and no extra model calls behind the owner's back.
    out += ['compression:', '  threshold_tokens: %d' % int(sup.get('compress_at_tokens', 150000)),
            'memory:', '  nudge_interval: 0']
    out += ['kanban:', '  auto_subscribe_on_create: true',
            # A small fixed toolset: every schema visible at once instead of tool_search round trips.
            'tools:', '  tool_search:', '    enabled: "off"']
    return '\n'.join(out) + '\n'


def render_distribution(team_dir, cfg, repo, dist):
    if dist.exists():
        shutil.rmtree(dist)
    dist.mkdir(parents=True)
    (dist / 'distribution.yaml').write_text('name: %s\nversion: %s\ndescription: %s\n' % (
        cfg['name'], yaml_scalar(str(cfg.get('version', '1.0.0'))), yaml_scalar(cfg.get('description', 'agent-roster team'))))
    soul = (team_dir / 'SOUL.md').read_text().rstrip() if (team_dir / 'SOUL.md').exists() else ''
    from .state import languages
    owner, internal = languages(cfg)
    names = agents.names()
    protocol = (ROOT / 'roster' / 'supervisor_protocol.md').read_text()
    for key, value in (('{owner_language}', owner), ('{internal_language}', internal),
                       ('{agents}', ', '.join(agents.get(n).LABEL for n in names) or 'none configured'),
                       ('{lanes}', ', '.join('`cli-%s`' % n for n in names)),
                       ('{agent_names}', ', '.join('`%s`' % n for n in names)),
                       ('{backups}', ', '.join(agents.backups()) or 'none configured')):
        protocol = protocol.replace(key, value)
    (dist / 'SOUL.md').write_text('%s\n\n%s\n### Roles available for worker cards\n%s\n' % (soul, protocol, roster(team_dir)))
    (dist / 'config.yaml').write_text(render_config(cfg, repo))
    if (team_dir / 'skills').is_dir():
        shutil.copytree(team_dir / 'skills', dist / 'skills')


def prepare_repo(repo, worktrees=None):
    """The project gets only the push guard (in .git/hooks); the agents' worktrees live in the team folder."""
    hook = Path(git(repo, 'rev-parse', '--path-format=absolute', '--git-path', 'hooks')) / 'pre-push'
    custom = subprocess.run(['git', '-C', str(repo), 'config', 'core.hooksPath'], capture_output=True, text=True).stdout.strip()
    if hook.exists() and HOOK_MARK not in hook.read_text() and OLD_HOOK_MARK not in hook.read_text():
        return ('WARNING: the project has its own pre-push hook (%s); it was kept, so pushes from agent worktrees are '
                'NOT guarded: add the lines of roster/install.py PRE_PUSH to it' % hook)
    hook.parent.mkdir(parents=True, exist_ok=True)      # with core.hooksPath set, --git-path points there
    hook.write_text('#!/bin/sh\n%s\nAGENT_TREES=%s\n%s' % (HOOK_MARK, shlex.quote(os.path.realpath(worktrees or '/nonexistent')),
                                                           PRE_PUSH.split('\n', 1)[1]))
    hook.chmod(hook.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return 'pre-push guard installed' + (' in %s (core.hooksPath)' % hook.parent if custom else '')


def link_plugins(profile_home, provider_source):
    """Symlink the shared plugins into the profile (plugins are per profile in Hermes)."""
    plugins = profile_home / 'plugins'; plugins.mkdir(parents=True, exist_ok=True)
    provider = supervisor_provider().HERMES_PROVIDER
    for name, src in (('agent-roster', ROOT / 'plugin' / 'agent-roster'), (provider, provider_source)):
        dst = plugins / name
        if dst.is_symlink():
            dst.unlink()
        if not dst.exists():  # a real copy installed by the owner is left alone
            dst.symlink_to(Path(src).resolve())


def install(team_dir, provider_source=None):
    team_dir, cfg, repo = load_team(team_dir)
    name = cfg['name']
    root = hermes_root()
    driver = supervisor_provider()
    candidates = [Path(provider_source)] if provider_source else \
        [root / 'plugins' / driver.HERMES_PROVIDER, Path.home() / '.hermes' / 'plugins' / driver.HERMES_PROVIDER]
    provider_source = next((c for c in candidates if (c / 'plugin.yaml').exists()), candidates[0])
    if not (provider_source / 'plugin.yaml').exists():
        raise ValueError('the Supervisor\'s Hermes provider plugin is not at %s; install it with `%s`'
                         % (provider_source, driver.HERMES_PLUGIN_INSTALL))
    dist = HOME / 'teams' / name / 'dist'
    render_distribution(team_dir, cfg, repo, dist)
    profile_home = root / 'profiles' / name
    if (profile_home / 'distribution.yaml').exists():
        hermes('profile', 'update', name, '--force-config', '-y')
    else:
        hermes('profile', 'install', str(dist), '--name', name, '-y', '--force')
    link_plugins(profile_home, provider_source)
    boards = hermes('kanban', 'boards', 'list', '--json', check=False)
    if '"%s"' % name not in boards:
        hermes('kanban', 'boards', 'create', name, '--default-workdir', str(repo))
    notifications = cfg.get('notifications', {})
    registry = {'name': name, 'profile': name, 'board': name, 'repo': str(repo), 'team_dir': str(team_dir),
                **cfg.get('workers', {}), **cfg.get('session', {}), 'supervisor': cfg.get('supervisor', {}),
                'notifications': notifications, 'approval': cfg.get('approval', 'autonomous'),
                'network': cfg.get('network', {}), 'language': cfg.get('language', {}),
                'preview': cfg.get('preview'), 'services': cfg.get('services')}
    if notifications.get('progress_every_minutes'):
        registry['report_every_minutes'] = notifications['progress_every_minutes']
    memory = team_dir / 'memory' / 'PROJECT.md'
    if not memory.exists():
        memory.parent.mkdir(parents=True, exist_ok=True)
        memory.write_text(MEMORY_TEMPLATE)
    (HOME / 'teams').mkdir(parents=True, exist_ok=True)
    (HOME / 'teams' / (name + '.json')).write_text(json.dumps(registry, indent=1))
    ignore = team_dir / '.gitignore'                     # the agents' worktrees are not part of the team repository
    if 'worktrees/' not in (ignore.read_text().split() if ignore.exists() else []):
        ignore.write_text((ignore.read_text().rstrip('\n') + '\n' if ignore.exists() and ignore.read_text().strip() else '')
                          + 'worktrees/\n')
    hook = prepare_repo(repo, team_dir / 'worktrees')
    return {'team': name, 'profile_home': str(profile_home), 'repo': str(repo), 'git': hook,
            'next': ['Put TELEGRAM_BOT_TOKEN and TELEGRAM_ALLOWED_USERS into %s/.env (never into the team repo)' % profile_home,
                     'Restart the gateway: hermes gateway restart',
                     'Make sure the lane runner service is running: systemctl --user status agent-roster-lanes']}
