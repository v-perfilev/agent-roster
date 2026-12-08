"""Backup Supervisor: the Supervisor's turn on another agent CLI while the Supervisor's own is unavailable.

Hermes runs the Supervisor only on a provider it supports with a subscription (see roster/agents: a driver with
HERMES_PROVIDER). When that is out (usage limit, outage), this module takes the Supervisor's turn with one of the
other configured agent CLIs in a read-only sandbox: it gets the same context
(team SOUL and protocol, project memory, conversation journal, board, work session), answers in a fixed JSON
schema, and its actions are executed here with the same rules as the plugin applies to the Supervisor.
Everything it says and does goes into the journal, so the Supervisor picks up from there when it is back.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from . import agents, quota
from .state import languages, locked, notice, read_json, write_json

ACTIONS = ('create_card', 'block_card', 'unblock_card', 'comment_card', 'archive_card', 'session', 'remember', 'push')
SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['reply', 'actions'],
    'properties': {
        'reply': {'type': 'string', 'description': 'Message to the owner, or [SILENT] when there is nothing worth telling'},
        'actions': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False,
            'required': ['type', 'id', 'title', 'body', 'assignee', 'skills', 'parents', 'text', 'action', 'hours',
                         'source', 'target'],
            'properties': {
                'type': {'type': 'string', 'enum': list(ACTIONS)},
                'id': {'type': 'string'}, 'title': {'type': 'string'}, 'body': {'type': 'string'},
                'assignee': {'type': 'string'}, 'skills': {'type': 'array', 'items': {'type': 'string'}},
                'parents': {'type': 'array', 'items': {'type': 'string'}}, 'text': {'type': 'string'},
                'action': {'type': 'string'}, 'hours': {'type': 'number'},
                'source': {'type': 'string'}, 'target': {'type': 'string'}}}}}}
LANES = ('cli-any',) + tuple('cli-' + name for name in agents.DRIVERS)


def hermes(*args, timeout=120, stdin=None):
    r = subprocess.run(['hermes', *args], capture_output=True, text=True, timeout=timeout, input=stdin)
    if r.returncode:
        raise RuntimeError('hermes %s: %s' % (' '.join(args[:3]), (r.stderr or r.stdout)[-500:]))
    return r.stdout


def board_summary(team, detail=6):
    board = team.cfg['board']
    try:
        cards = json.loads(hermes('kanban', '--board', board, 'list', '--json'))
    except (RuntimeError, ValueError):
        return '(board unavailable)'
    cards = [c for c in (cards if isinstance(cards, list) else cards.get('tasks', [])) if c.get('assignee') != 'roster-watchdog']
    lines = ['%s [%s] %s (%s)' % (c['id'], c.get('status'), c.get('title'), c.get('assignee')) for c in cards[-40:]]
    finished = [c for c in cards if c.get('status') in ('done', 'blocked')][-detail:]
    for c in finished:
        try:
            d = json.loads(hermes('kanban', '--board', board, 'show', c['id'], '--json'))
            lines.append('--- %s %s report:\n%s' % (c['id'], c['status'], (d.get('latest_summary') or '')[:1200]))
        except (RuntimeError, ValueError):
            pass
    return '\n'.join(lines) or '(empty board)'


def build_prompt(team, trigger, kind):
    soul = home_file(team, 'dist/SOUL.md')
    journal = '\n'.join('[%s] %s: %s' % (time.strftime('%H:%M', time.localtime(r['t'])), r['who'], r['text'][:800])
                        for r in team.journal_tail(25))
    s = team.session()
    session = ('active, goal: %s, %s, approval mode: %s' % (s.get('goal'), 'PAUSED' if s.get('paused') else
               '%d min left' % ((s.get('deadline', 0) - time.time()) / 60), team.approval_mode())
               if s.get('active') else 'no active work session')
    return '\n\n'.join([
        'You are the BACKUP Supervisor of this team: the regular Supervisor model is unavailable, so you '
        'take its turn now. Act exactly as the Supervisor would, following the team instructions below. You may '
        'read the repository (read-only) to check facts. You cannot run tools for the team directly: you act only '
        'through the "actions" of your JSON answer, which the harness executes. Keep the owner informed concisely; '
        'use reply "[SILENT]" for routine events with nothing worth telling. Write "reply" in %s; write every action '
        'text (card titles and bodies, comments, memory) in %s.' % languages(team.cfg),
        '# Team instructions\n' + soul,
        '# Project memory (core)\n' + (team.memory_core() or '(empty)'),
        '# Recent conversation and events\n' + (journal or '(none)'),
        '# Work session\n' + session,
        '# Kanban board\n' + board_summary(team),
        '# Quota\n' + quota.summary(),
        '# Now handle this %s\n%s' % ('message from the owner' if kind == 'message' else 'event', trigger),
        '# Answer format\nReturn only JSON matching the schema. Every action object must carry all fields; use "" / [] / 0 '
        'for fields that do not apply. Action types: create_card(title, body, assignee in %s, skills=[role], parents=[card '
        'ids]); block_card(id, text=reason) to stop a card; unblock_card(id); comment_card(id, text) to correct a card '
        'before unblocking it; archive_card(id); session(action=start|pause|resume|extend|finish|approve, hours, '
        'text=goal or summary; approve: the owner\'s message approves your plan in supervised mode); remember(text) '
        'for durable project facts and decisions; push(source=local branch, target=remote '
        'branch) ONLY if the owner explicitly asked for a push; it authorizes one push to the branch they named, or, if '
        'they named none, the exact operation you proposed and they confirmed.' % ', '.join(LANES)])


def home_file(team, rel):
    try:
        return (team.dir / rel).read_text()
    except OSError:
        return ''


def run_cli(cli, prompt, repo, timeout=600):
    exe = agents.executable(cli)
    if not exe:
        raise FileNotFoundError(cli)
    driver = agents.get(cli)
    if not driver.PROMPT_ON_STDIN and len(prompt.encode()) > lanes_limit():
        raise RuntimeError('prompt too long for %s' % cli)
    from . import lanes
    with tempfile.TemporaryDirectory() as d:
        argv, stdin = driver.backup_command(exe, prompt, repo, SCHEMA, Path(d), lanes.credential_paths())
        r = subprocess.run(argv, cwd=repo, input=stdin, capture_output=True, text=True, timeout=timeout,
                           env=lanes.worker_env(cli, {'name': 'backup'}), start_new_session=True)
        text = driver.backup_text(r.stdout, Path(d))
        failure = quota.classify_failure(r.stderr[-3000:]) if r.returncode else None
        if r.returncode or not text.strip():
            raise RuntimeError('%s backup turn failed (%s): %s' % (cli, failure or 'error', (r.stderr or r.stdout)[-600:]))
        start, end = text.find('{'), text.rfind('}')
        return json.loads(text[start:end + 1])


def lanes_limit():
    from .lanes import ARG_PROMPT_BYTES
    return ARG_PROMPT_BYTES


def execute(team, actions, trigger_kind='event'):
    board, done = team.cfg['board'], []
    for a in actions or []:
        kind = a.get('type')
        try:
            if kind == 'create_card':
                s = team.session()
                if s.get('active') and (s.get('paused') or time.time() > s.get('deadline', 1e18)):
                    done.append('refused create_card: session paused or over'); continue
                if team.approval_mode() == 'supervised' and not team.granted('approve'):
                    done.append('refused create_card: supervised mode, waiting for the owner\'s approval'); continue
                args = ['kanban', '--board', board, 'create', a['title'][:200], '--body', a.get('body') or a['title'],
                        '--assignee', a.get('assignee') if a.get('assignee') in LANES else 'cli-any',
                        '--workspace', 'scratch', '--json']   # the lane runner makes its worktree
                for p in a.get('parents') or []:
                    args += ['--parent', p]
                for sk in a.get('skills') or []:
                    args += ['--skill', sk]
                done.append('created %s "%s" (%s)' % (json.loads(hermes(*args))['id'], a['title'][:80], args[args.index('--assignee') + 1]))
            elif kind in ('block_card', 'unblock_card', 'archive_card'):
                verb = kind.split('_')[0]
                if verb == 'block':
                    team.note_self_block(a['id'])
                hermes('kanban', '--board', board, verb, a['id'], *([a.get('text') or 'stopped by the supervisor']
                                                                     if verb == 'block' else []))
                done.append('%s %s' % (verb, a['id']))
            elif kind == 'comment_card':
                hermes('kanban', '--board', board, 'comment', a['id'], a['text'], '--author', 'supervisor')
                done.append('commented %s: %s' % (a['id'], a['text'][:200]))
            elif kind == 'session' and a.get('action') == 'approve':
                if trigger_kind != 'message':
                    done.append('refused approve: only in answer to the owner\'s message'); continue
                team.grant('approve'); done.append('plan approved by the owner')
            elif kind == 'session':
                done.append(session_action(team, a.get('action'), a.get('hours'), a.get('text')))
            elif kind == 'remember':
                team.remember(a['text']); done.append('remembered: ' + a['text'][:300])
            elif kind == 'push':
                done.append(push(team, a.get('source'), a.get('target')))
        except (RuntimeError, ValueError, KeyError) as exc:
            done.append('failed %s: %s' % (kind, exc))
    return done


def session_action(team, action, hours=None, text=None):
    now = time.time(); s = team.session()
    if action == 'start' and hours:
        team.update(active=True, goal=text or s.get('goal', ''), started=now, deadline=now + float(hours) * 3600,
                    paused=False, deadline_announced=None, idle_wakes=0, last_wake=now, last_report=now, finished=None,
                    quiet_until=None)
    elif action == 'extend' and s.get('active'):
        team.update(deadline=max(s['deadline'], now) + float(hours or 1) * 3600, deadline_announced=None)
    elif action in ('pause', 'resume'):
        team.update(paused=action == 'pause', idle_wakes=0, last_wake=now)
    elif action == 'wait' and s.get('active') and hours:
        until = min(now + float(hours) * 3600, s['deadline'])
        team.update(quiet_until=until, quiet_reason=(text or '')[:300], idle_wakes=0)
        return 'quiet until %s' % time.strftime('%H:%M', time.localtime(until))
    elif action == 'finish':
        # Running worker cards stop and queued ones are blocked by the lane runner (nothing starts by itself after).
        team.update(active=False, paused=False, finished=now, outcome=(text or '')[:2000], quiet_until=None)
    else:
        return 'ignored session action %r' % action
    return 'session ' + action


def push(team, source, target):
    """The single push path: exactly one owner-authorized operation, never forced."""
    import re
    import secrets
    for value in (source, target):
        if not value or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,200}', value) or '..' in value:
            return 'push refused: invalid ref %r (no "+", options or ranges)' % value

    def do_push():
        ticket = secrets.token_hex(16); tickets = quota.HOME / 'push-tickets'; tickets.mkdir(parents=True, exist_ok=True)
        (tickets / ticket).write_text(json.dumps({'source': source, 'target': target, 'team': team.name}))
        try:
            r = subprocess.run(['git', 'push', '--no-force-with-lease', 'origin', '%s:refs/heads/%s' % (source, target)],
                               cwd=team.cfg['repo'], capture_output=True, text=True, timeout=300,
                               env={**os.environ, 'ROSTER_PUSH_TICKET': ticket})
        finally:
            (tickets / ticket).unlink(missing_ok=True)
        return r.returncode == 0, (r.stderr or r.stdout)[-500:]

    ok, output = team.run_push(source, target, do_push)
    if ok:
        team.journal('roster', 'git push %s -> origin/%s: ok' % (source, target))
        return 'pushed %s to origin/%s' % (source, target)
    if output.startswith(('no open push request', 'the owner')):
        return 'push refused: ' + output
    team.journal('roster', 'git push %s -> origin/%s: FAILED' % (source, target))
    return 'push failed: ' + output


def deliver(team, text):
    """Send a message to the owner's chat without any model (hermes send)."""
    target = team.notify_target()
    if not text or text.strip().upper() in ('[SILENT]', 'SILENT', 'NO_REPLY') or not target.get('platform'):
        return False
    dest = '%s:%s' % (target['platform'], target['chat_id']) + (':%s' % target['thread_id'] if target.get('thread_id') else '')
    try:
        hermes('-p', team.cfg.get('profile', team.name), 'send', '--to', dest, '-f', '-', '-q', stdin=text, timeout=60)
        return True
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return False


def available_clis(team):
    lanes = read_json(quota.HOME / 'lanes.json', {}) or {}
    cooling = {k for k, v in (lanes.get('cooldown') or {}).items() if v > time.time()}
    order = (team.cfg.get('supervisor') or {}).get('backup_order') or agents.backups()
    return [c for c in order if c in agents.DRIVERS and c not in cooling and not quota.exhausted_until(c)
            and agents.executable(c)]


def take_turn(team, trigger, kind='message', runner=None):
    """One Supervisor turn on the first available backup CLI. Returns (reply, actions_done, cli)."""
    runner = runner or run_cli
    team.journal('owner' if kind == 'message' else 'event', trigger)
    prompt = build_prompt(team, trigger, kind)
    errors = []
    for cli in available_clis(team):
        try:
            out = runner(cli, prompt, team.cfg['repo'])
        except Exception as exc:  # next CLI
            errors.append(str(exc)[:300]); continue
        done = execute(team, out.get('actions'), kind)
        reply = (out.get('reply') or '').strip()
        # The reply is written before the actions run: never let it claim something that was refused or failed.
        problems = [d for d in done if d.startswith(('refused', 'failed', 'push refused', 'push failed', 'ignored'))]
        if problems:
            reply = ('' if reply.upper() in ('', '[SILENT]') else reply + '\n\n') + \
                notice(team.cfg, 'not_done') + '; '.join(problems)
        team.journal('backup:' + cli, reply + (('\n[actions: %s]' % '; '.join(done)) if done else ''))
        return reply, done, cli
    msg = notice(team.cfg, 'all_down') % ('; '.join(errors)[:300] or 'no backup CLI available')
    team.journal('roster', msg)
    return msg, [], None


def submit(team, text, kind):
    """Queue a message/event for the backup Supervisor; one turn at a time per team across all processes.

    The gateway plugin and the lane runner both call this. Whoever holds the team's backup lock drains the queue, so
    nothing that arrives during a running backup turn is lost, and no two backup turns run concurrently."""
    import threading
    queue = team.dir / 'backup-queue.json'
    with locked(queue):
        pending = read_json(queue, []) or []
        write_json(queue, pending + [{'kind': kind, 'text': text}])

    def drain():
        team.dir.mkdir(parents=True, exist_ok=True)
        with open(team.dir / 'backup.lock', 'w') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # the current holder will pick up our item
            while True:
                with locked(queue):
                    items = read_json(queue, []) or []
                    write_json(queue, [])
                if not items:
                    return
                kind_ = 'message' if any(i['kind'] == 'message' for i in items) else 'event'
                trigger = '\n\n'.join(('Owner: ' if i['kind'] == 'message' else 'Event: ') + i['text'] for i in items) \
                    if len(items) > 1 else items[0]['text']
                reply, _, _ = take_turn(team, trigger, kind_)
                deliver(team, reply)
    t = threading.Thread(target=drain, daemon=True, name='roster-backup-' + team.name)
    t.start()
    return t
