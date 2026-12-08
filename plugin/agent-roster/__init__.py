"""agent-roster: what a team Supervisor needs on top of Hermes.

Tools      work_session (goal, deadline, autonomous|supervised), project_memory, quota_status, git_push.
Hooks      * genuine owner messages (post_gateway_admission): open push / plan-approval grants, remember the chat,
             journal the conversation, and hand the message to the backup Supervisor when its agent is out;
           * every turn (pre_llm_call): one-line status, the core of the project memory and what the backup
             Supervisor did meanwhile; Kanban wake-ups go to the backup Supervisor while the agent is out;
           * tools (pre_tool_call): Kanban calls pinned to the team board, worker-card defaults and rules,
             session / approval gates, the push gate; (post_tool_call) card notifications as silent wake-ups;
           * provider errors (api_request_error): mark the Supervisor's agent unavailable on a usage limit.
Commands   /work and /quota answer without any model.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from roster import agents, backup, quota, state  # noqa: E402

LANES = backup.LANES
# The synthesis reads every answer at once: past ~40 participants it would no longer fit one model's context.
SWARM_DEFAULT, SWARM_CONFIRM, SWARM_MAX = 10, 20, 40


def new_work_refusal(team):
    """Why no new cards may be created right now (None if they may)."""
    s = team.session()
    if s.get('active') and (s.get('paused') or time.time() > s.get('deadline', 1e18)):
        return 'The work session is paused or past its deadline: do not create new tasks. Report to the owner instead.'
    if team.approval_mode() == 'supervised' and not team.granted('approve'):
        return ('Supervised mode: present your plan to the owner and wait for an explicit go-ahead before dispatching '
                'tasks.')
    return None
CARD_ID = re.compile(r'\bt_[0-9a-f]{8}\b')
SELF_BLOCK_WINDOW = 600
APPROVAL_WINDOW = 900     # work_session(approve) only in a turn caused by an owner message this recent


def supervisor_provider():
    sup = agents.supervisor()
    return agents.get(sup).HERMES_PROVIDER if sup else None


def swarm_defaults(team):
    """Participant models and the synthesizer: config.json "brainstorm", else every agent of the host, and the
    Supervisor's own agent and model for the synthesis."""
    cfg = (state.read_json(quota.HOME / 'config.json', {}) or {}).get('brainstorm') or {}
    sup = agents.supervisor()
    model = (team.cfg.get('supervisor') or {}).get('model')
    synth = cfg.get('synthesizer') or (('%s:%s' % (sup, model)) if sup and model else sup) or (agents.names() or [''])[0]
    return list(cfg.get('models') or agents.names()), synth


def fmt_left(seconds):
    seconds = max(0, int(seconds))
    return '%dh%02dm' % (seconds // 3600, seconds % 3600 // 60)


def status_line(team):
    s = team.session(); lanes = state.read_json(quota.HOME / 'lanes.json', {}) or {}
    counts = (lanes.get('teams') or {}).get(team.name, {})
    board = ', '.join('%s %d' % (k, v) for k, v in sorted(counts.items()) if k != 'archived') or 'empty'
    if s.get('active'):
        when = 'paused' if s.get('paused') else ('OVER (deadline passed)' if time.time() > s['deadline'] else
                                                 fmt_left(s['deadline'] - time.time()) + ' left')
        head = 'Work session %s, %s mode, goal: %s' % (when, team.approval_mode(), s.get('goal', '')[:300])
    elif s.get('paused'):
        head = 'All work PAUSED by the owner, no work session (worker cards do not start; /work resume)'
    else:
        head = 'No active work session (%s mode)' % team.approval_mode()
    if s.get('active') and (s.get('quiet_until') or 0) > time.time():
        head += ', waiting until %s (%s)' % (time.strftime('%H:%M', time.localtime(s['quiet_until'])),
                                            (s.get('quiet_reason') or '')[:100])
    cool = ', '.join('%s until %s' % (k, time.strftime('%H:%M', time.localtime(v))) for k, v in (lanes.get('cooldown') or {}).items()
                     if v > time.time())
    runner = '' if time.time() - lanes.get('updated', 0) < 300 else ' LANE RUNNER NOT RUNNING: worker cards will not start.'
    grants = ' Owner approved the plan.' if team.granted('approve') else ''
    push = team.push_state()
    if push:
        grants += (' Owner asked for ONE push to %s.' % push['target'] if push.get('target') else
                   ' Owner confirmed ONE push %(source)s -> %(target)s.' % push['proposed'] if push.get('confirmed_at') else
                   ' Owner asked for a push without naming a branch: propose the exact operation and get a yes.')
    from roster import gpu
    machines = gpu.summary(team.name)
    gpus = (' GPU machines: %s.' % machines) if machines else ''
    return '[roster] %s. Board: %s.%s%s%s%s' % (head, board, gpus, (' CLIs cooling down: ' + cool + '.') if cool else '',
                                               runner, grants)


def kanban_json(team, *args):
    r = subprocess.run(['hermes', 'kanban', '--board', team.cfg['board'], *args, '--json'], capture_output=True, text=True,
                       timeout=20)
    return json.loads(r.stdout) if r.returncode == 0 else None


def triage_wake(team, message):
    """Decide without a model whether a Kanban wake-up needs a Supervisor turn now.

    'suppress': a block the Supervisor caused itself; 'defer': an intermediate card finished while its dependants and
    other work are already queued — kept for the next decision point; 'deliver': everything else (failures, the last card
    of a chain, an idle board, watchdog reminders)."""
    if not (team.cfg.get('notifications') or {}).get('coalesce', True):
        return 'deliver'
    ids = CARD_ID.findall(message or '')
    if len(set(ids)) != 1:
        return 'deliver'
    try:
        detail = kanban_json(team, 'show', ids[0])
        cards = kanban_json(team, 'list')
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 'deliver'
    if not detail:
        return 'deliver'
    task = detail.get('task', detail)
    if task.get('assignee') == 'roster-watchdog':
        return 'deliver'
    blocked = state.read_json(team.dir / 'self_blocked.json', {}) or {}
    if task.get('status') != 'done' and time.time() - blocked.get(task['id'], 0) < SELF_BLOCK_WINDOW:
        return 'suppress'   # the Supervisor stopped (and maybe already restarted) this card itself
    if task.get('status') != 'done':
        return 'deliver'
    cards = cards if isinstance(cards, list) else (cards or {}).get('tasks', [])
    by_id = {c.get('id'): c for c in cards}
    children = [c if isinstance(c, dict) else by_id.get(c, {'id': c, 'status': 'todo'}) for c in detail.get('children') or []]
    active = [c for c in cards if c.get('status') in ('ready', 'running', 'todo') and c.get('assignee') != 'roster-watchdog']
    pending_children = [c for c in children if c.get('status') not in ('done', 'archived')]
    return 'defer' if pending_children and active else 'deliver'


def catch_up(team, since, current=''):
    """What happened while the Supervisor's agent was out, for its first turn back: the owner's messages in full,
    events in one line, the backup's replies and actions. Empty when the backup did not act since its last answer."""
    rows = team.journal_tail(40, since=since)
    if not any(r['who'].startswith('backup') for r in rows):
        return ''
    lines, seen = [], set()
    for r in rows:
        if r['who'] == 'supervisor' or (r['who'], r['text']) in seen or (r['who'] == 'owner' and r['text'] == current):
            continue
        seen.add((r['who'], r['text']))
        text = (r['text'] or '').strip()
        text = text[:1500] if r['who'] == 'owner' else (text.splitlines() or [''])[0][:200] if r['who'] == 'event' \
            else text[:600]
        lines.append('%s %s: %s' % (time.strftime('%H:%M', time.localtime(r['t'])), r['who'], text))
    return '\n'.join(lines)


def run_backup(team, text, kind):
    """Backup Supervisor turn in the background (queued, one per team across processes); reply sent without a model."""
    return backup.submit(team, text, kind)


LOCAL_PLATFORMS = ('cli', 'tui', 'desktop', 'local')


def record_owner_intent(team, text):
    """Owner text only: a push request opens a one-time push; a plain yes confirms a proposed push. (Plan approval in
    supervised mode is the Supervisor's work_session(approve) in the turn of the owner's message.)"""
    if state.push_requested(text):
        pending = team.push_state()
        if pending and pending.get('proposed') and not pending.get('confirmed_at') and not state.push_target(text):
            team.confirm_push()        # "yes, push it" answers the proposed operation instead of opening a new request
        else:
            team.request_push(text)
    elif state.plain_yes(text):
        team.confirm_push()


def remember_local_chat(team, ctx):
    """Local (TUI/desktop) sessions: the watchdog wakes them through their session key, like Hermes' own Kanban."""
    if team.session().get('notify'):
        return
    try:
        from gateway.session_context import bound_session_key
        key = bound_session_key()
    except Exception:
        key = ''
    if key:
        team.update(notify={'platform': 'tui', 'chat_id': key, 'profile': ctx.profile_name})


def needs_team(team, default=None):
    """Tools and hooks are registered in every profile that enables the plugin; they act only in team profiles."""
    def wrap(fn):
        def inner(*a, **kw):
            if not team:
                return default
            return fn(*a, **kw)
        return inner
    return wrap


def register(ctx):
    team = state.Team(ctx.profile_name)
    only_team = needs_team(team)
    tool_only_team = needs_team(team, json.dumps({'error': 'this profile is not an agent-roster team (agent-roster init / reconfigure)'}))

    # ------------------------------------------------------------------ tools
    @tool_only_team
    def work_session(args, **kw):
        action = args.get('action', 'status')
        if action == 'start' and not (0 < float(args.get('hours') or 0) <= 168 and (args.get('goal') or '').strip()):
            return json.dumps({'error': 'start needs goal and 0 < hours <= 168'})
        if action in ('extend', 'wait') and not team.session().get('active'):
            return json.dumps({'error': 'no active work session'})
        if action == 'wait':
            minutes = float(args.get('minutes') or 0)
            if not 0 < minutes <= 24 * 60 or not (args.get('reason') or '').strip():
                return json.dumps({'error': 'wait needs minutes (1..1440) and a reason'})
            result = backup.session_action(team, 'wait', minutes / 60, args['reason'])
            return json.dumps({'status': status_line(team), 'result': result}, ensure_ascii=False)
        if action == 'approve':
            turn = team.supervisor_state().get('turn') or {}
            if not (turn.get('owner') and time.time() - turn.get('at', 0) < APPROVAL_WINDOW):
                return json.dumps({'error': 'only in your answer to the owner\'s own message approving the plan'})
            team.grant('approve')
            team.journal('supervisor', 'plan approved by the owner: ' + (args.get('summary') or '')[:500])
            return json.dumps({'status': status_line(team)}, ensure_ascii=False)
        if action == 'status':
            pass
        elif action in ('start', 'extend', 'pause', 'resume', 'finish'):
            backup.session_action(team, action, args.get('hours'), args.get('goal') if action == 'start' else args.get('summary'))
            if action == 'start' and args.get('approval') in ('autonomous', 'supervised'):
                team.update(approval=args['approval'])
            if action == 'finish':
                team.journal('supervisor', 'work session finished: ' + (args.get('summary') or ''))
        else:
            return json.dumps({'error': 'unknown action'})
        return json.dumps({'status': status_line(team)}, ensure_ascii=False)

    ctx.register_tool('work_session', 'roster', {
        'name': 'work_session',
        'description': ('Autonomous work session of the team. start: the owner gave a goal and a time budget ("continue the '
                        'research, you have 9 hours"); optional approval="supervised" when the owner wants to approve plans '
                        'before work starts, "autonomous" otherwise. The runner then keeps you working until the goal is '
                        'reached or the deadline passes. pause/resume: the owner asked to pause or continue (pause also stops '
                        'running worker cards; their work is saved). extend: more hours. wait(minutes, reason): you are '
                        'deliberately waiting (e.g. GPU training runs for hours) — no idle reminders and no automatic pause '
                        'until then; you are woken when the time is up or a card finishes. finish: the goal is reached or '
                        'objectively impossible — call it after reporting; running and queued worker cards are stopped. '
                        'approve(summary): supervised mode — the owner\'s message you are answering approves your plan '
                        '(also "yes, but without X": then adjust the plan); only then can you create cards. '
                        'status: current state.'),
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['start', 'status', 'extend', 'wait', 'approve', 'pause', 'resume',
                                                  'finish']},
            'goal': {'type': 'string'}, 'hours': {'type': 'number'}, 'summary': {'type': 'string'},
            'minutes': {'type': 'number'}, 'reason': {'type': 'string'},
            'approval': {'type': 'string', 'enum': ['autonomous', 'supervised']}},
            'required': ['action']}}, work_session, description='Team work session control')

    @tool_only_team
    def project_memory(args, **kw):
        action = args.get('action', 'read')
        if action == 'read':
            return json.dumps({'path': str(team.memory_path), 'memory': team.memory_for_reading()}, ensure_ascii=False)
        if action == 'remember':
            team.remember(args.get('text', ''), args.get('section') or 'Log')
        elif action == 'rewrite':
            text = args.get('text', '')
            if len(text) > 40000 or '## Core' not in text:
                return json.dumps({'error': 'rewrite needs the full document with a "## Core" section (max 40k chars)'})
            team.rewrite_memory(text)
        else:
            return json.dumps({'error': 'unknown action'})
        return json.dumps({'ok': True, 'path': str(team.memory_path)})

    ctx.register_tool('project_memory', 'roster', {
        'name': 'project_memory',
        'description': ('Long-term memory of this PROJECT, shared with workers and with the backup Supervisor, kept in the '
                        'team repository (your built-in `memory` tool is only for the owner\'s personal preferences). '
                        'remember(text, section=Core|Decisions|Log): add a durable fact, decision or result (Core is shown '
                        'to you and to every worker — keep it short and current, under ~2000 characters). read: Core and '
                        'Decisions in full, the recent Log. rewrite(text): replace the whole document after curating (keep '
                        'a "## Core" section; the previous version is kept as PROJECT.md.bak).'),
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['read', 'remember', 'rewrite']}, 'text': {'type': 'string'},
            'section': {'type': 'string', 'enum': ['Core', 'Decisions', 'Log']}}, 'required': ['action']}},
        project_memory, description='Project memory')

    @tool_only_team
    def quota_status(args, **kw):
        lanes = state.read_json(quota.HOME / 'lanes.json', {}) or {}
        return json.dumps({'quota': quota.summary(), 'cli_cooldowns': lanes.get('cooldown', {}),
                           'cli_slots_in_use': lanes.get('slots', {})}, ensure_ascii=False)

    ctx.register_tool('quota_status', 'roster', {
        'name': 'quota_status', 'description': 'Remaining subscription quota of the agent CLIs '
        '(shared by all teams on this host) and which worker CLIs are cooling down.',
        'parameters': {'type': 'object', 'properties': {}}}, quota_status, description='Subscription quota')

    @tool_only_team
    def git_push(args, **kw):
        source = (args.get('source') or '').strip()
        return json.dumps({'result': backup.push(team, source, (args.get('target') or source).strip())})

    @tool_only_team
    def git_branch(args, **kw):
        name, source = (args.get('name') or '').strip(), (args.get('source') or '').strip()
        for value in (name, source):
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,200}', value) or '..' in value:
                return json.dumps({'error': 'invalid branch or ref %r' % value})
        if name.startswith('wt/'):
            return json.dumps({'error': 'wt/ branches belong to worker cards'})
        r = subprocess.run(['git', 'branch', '-f', name, source], cwd=team.cfg['repo'], capture_output=True, text=True)
        if r.returncode:
            return json.dumps({'error': (r.stderr or r.stdout)[-300:]})
        return json.dumps({'ok': True, 'branch': name, 'at': source})

    ctx.register_tool('git_branch', 'roster', {
        'name': 'git_branch',
        'description': ('Create or move a local branch of the project repository to a ref (e.g. name="feature/days", '
                        'source="wt/t_1234"), without checking anything out. Use it to name finished results; merging '
                        'and testing happen in worker cards.'),
        'parameters': {'type': 'object', 'properties': {'name': {'type': 'string'}, 'source': {'type': 'string'}},
                       'required': ['name', 'source']}}, git_branch, description='Local branch')

    @tool_only_team
    def preview(args, **kw):
        from roster import preview as pv
        action, name = args.get('action', 'list'), (args.get('name') or '').strip()
        try:
            if action == 'start':
                rec = pv.start(team.cfg, name, args.get('ref') or 'HEAD', float(args.get('hours', 24)))
                return json.dumps({'url': rec['url'], 'commit': rec['commit'][:10], 'expires': rec['expires'],
                                   'private': rec['private'],
                                   'note': None if rec['private'] else 'only reachable on the server itself: private '
                                           'access (WireGuard/Tailscale) is not configured or not up'})
            if action == 'stop':
                return json.dumps({'stopped': pv.stop(team.cfg, name)})
            return json.dumps({'previews': [{k: r.get(k) for k in ('name', 'ref', 'commit', 'url', 'expires', 'alive')}
                                            for r in pv.records(team.cfg)]})
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return json.dumps({'error': str(exc)[:500]})

    ctx.register_tool('preview', 'roster', {
        'name': 'preview',
        'description': ('Private preview of the project for the owner: start(name, ref, hours) serves an exact branch or '
                        'commit (e.g. ref="wt/t_1234", name="lesson-b") and returns a URL only the owner can open; '
                        'hours=0 keeps it until stopped (use that for the stable version). stop(name); list. Send the '
                        'URL to the owner. Previews run sandboxed and expire automatically.'),
        'parameters': {'type': 'object', 'properties': {
            'action': {'type': 'string', 'enum': ['start', 'stop', 'list']}, 'name': {'type': 'string'},
            'ref': {'type': 'string'}, 'hours': {'type': 'number'}}, 'required': ['action']}},
        preview, description='Private preview')

    ctx.register_tool('git_push', 'roster', {
        'name': 'git_push',
        'description': ('Push a local branch of the project repository to origin, once, on the owner\'s explicit request. '
                        'One request authorizes one push: to the branch the owner named, or, if they named none, to the exact '
                        'operation you proposed and they confirmed (the tool tells you when to ask). Never force.'),
        'parameters': {'type': 'object', 'properties': {
            'source': {'type': 'string', 'description': 'Local branch or commit, e.g. wt/t_1a2b3c4d or feature/x'},
            'target': {'type': 'string', 'description': 'Remote branch name, e.g. master (default: same as source)'}},
            'required': ['source']}}, git_push, description='Authorized git push')

    # ------------------------------------------------------------------ hooks
    @only_team
    def on_admission(session_key=None, platform=None, source=None, text=None, **kw):
        """Only genuine inbound messages reach this hook (never Kanban wakes, injections or tool output)."""
        if source and platform:
            src = dict(source)
            team.update(notify={'platform': platform, 'chat_id': src.get('chat_id'), 'chat_type': src.get('chat_type'),
                                'thread_id': src.get('thread_id'), 'user_id': src.get('user_id'), 'profile': ctx.profile_name})
        if not text:
            return None
        record_owner_intent(team, text)
        if team.supervisor_down_until():
            run_backup(team, text, 'message')
            sup = team.supervisor_state()
            if sup.get('notified') == sup.get('marked_at'):
                return {'action': 'handled'}            # the owner was told once in this outage
            team.update_supervisor(notified=sup.get('marked_at'))
            return {'action': 'handled', 'reply': state.notice(team.cfg, 'backup')}
        team.journal('owner', text)
        team.update(last_owner_text=text.strip())
        return None

    @only_team
    def on_llm_call(session_id=None, user_message=None, platform=None, **kw):
        text = (user_message or '').strip()
        if platform in LOCAL_PLATFORMS:
            owner_turn = not text.startswith('[kanban]')       # local wake-ups are injected with this prefix
            if owner_turn:                                     # typed by the operator at the machine itself
                record_owner_intent(team, text)
                remember_local_chat(team, ctx)
        else:                                                  # messaging: the owner's text came through admission
            owner_turn = team.session().get('last_owner_text') == text
        if not owner_turn:
            verdict = triage_wake(team, user_message)
            if verdict != 'deliver':
                if verdict == 'defer':
                    with state.locked(team.dir / 'deferred.json'):
                        pending = state.read_json(team.dir / 'deferred.json', []) or []
                        state.write_json(team.dir / 'deferred.json', pending + [(user_message or '')[:1500]])
                return {'action': 'block', 'message': '[SILENT]'}  # no model call at all
        if team.supervisor_down_until() and not owner_turn:
            # A Kanban wake or other machinery turn while the agent is out: the backup Supervisor takes it.
            run_backup(team, user_message or '', 'event')
            return {'action': 'block', 'message': '[SILENT]'}
        # What this turn is about: if the agent runs out of quota in it, the backup Supervisor takes it over.
        team.update_supervisor(turn={'text': (user_message or '')[:6000], 'owner': owner_turn, 'at': time.time()})
        parts = [status_line(team)]
        with state.locked(team.dir / 'deferred.json'):
            deferred = state.read_json(team.dir / 'deferred.json', []) or []
            if deferred:
                state.write_json(team.dir / 'deferred.json', [])
        if deferred:
            parts.append('[card results since your last decision]\n' + '\n---\n'.join(deferred))
        # Hermes keeps this context in the conversation (each turn replays the earlier ones): the memory core goes in
        # once per conversation, and again only when it changed or the conversation was compacted.
        core = team.memory_core()
        shown = team.supervisor_state().get('core_shown') or {}
        digest = hashlib.sha1(core.encode()).hexdigest()[:16] if core else ''
        if core and shown != {'session': session_id, 'hash': digest}:
            parts.append('[project memory · core%s]\n' % (' · updated' if shown.get('session') == session_id else '') + core)
            team.update_supervisor(core_shown={'session': session_id, 'hash': digest})
        missed = catch_up(team, team.supervisor_state().get('last_turn', 0), text)
        if missed:
            parts.append('[while you were unavailable the backup Supervisor handled]\n' + missed)
        return {'context': '\n'.join(parts)}

    @only_team
    def after_llm_call(assistant_response=None, platform=None, **kw):
        if assistant_response and assistant_response.strip() not in ('[SILENT]', 'SILENT', 'NO_REPLY'):
            team.journal('supervisor', assistant_response)

    @only_team
    def after_api_request(provider=None, **kw):
        """Fires only after a successful provider response (a failed turn still ends with post_llm_call)."""
        if provider and provider == supervisor_provider():
            team.supervisor_answered()  # it answered: available again, and has seen everything so far

    @only_team
    def on_api_error(provider=None, model=None, reason=None, retryable=None, retry_count=None, max_retries=None, **kw):
        # Hermes' FailoverReason for usage limits: rate_limit (429, quota throttling) and billing (credit exhausted).
        if not provider or provider != supervisor_provider() or str(reason or '').lower() not in ('rate_limit', 'billing'):
            return
        if retryable is not False and not (retry_count is not None and max_retries is not None
                                           and retry_count + 1 >= max_retries):
            return  # Hermes backs off and retries: one 429 is not an outage
        sup = team.cfg.get('supervisor', {})
        chain = [str(m).lower() for m in [sup.get('model', 'opus')] + list(sup.get('fallback_models', ['sonnet']))]
        current = str(model or '').lower()
        position = next((i for i, m in enumerate(chain) if current == m or (m in current and len(m) > 3)), None)
        if position is not None and position < len(chain) - 1:
            return  # Hermes still has a fallback model to try
        if team.supervisor_down_until():
            return  # already out: hand over once per outage
        agent = agents.supervisor()
        until = quota.exhausted_until(agent) or time.time() + 300   # re-checked below; it is tried again then
        team.mark_supervisor_down(until)
        team.journal('roster', '%s unavailable (%s) until %s; the backup Supervisor takes over.'
                     % (agent, reason, time.strftime('%H:%M', time.localtime(until))))
        turn = team.supervisor_state().get('turn') or {}
        if turn.get('text') and time.time() - turn.get('at', 0) < 900:
            run_backup(team, turn['text'], 'message' if turn.get('owner') else 'event')   # the turn that failed

        def recheck():   # the real reset time, if the usage report shows one
            try:
                quota.refresh((agent,))
            except Exception:
                return
            exact = quota.exhausted_until(agent)
            if exact and team.supervisor_down_until():
                team.mark_supervisor_down(exact, keep_marked_at=True)
        import threading
        threading.Thread(target=recheck, daemon=True).start()

    def subscribe_wake(cid):
        """The Supervisor is woken when the card finishes; with card_events "notify" the owner also gets Hermes'
        own message per card."""
        target = team.notify_target()
        mode = 'wake' if (team.cfg.get('notifications') or {}).get('card_events', 'silent') == 'silent' else 'notify+wake'
        if cid and target.get('platform') == 'telegram' and target.get('chat_id'):
            argv = ['hermes', 'kanban', '--board', team.cfg['board'], 'notify-subscribe', cid, '--platform', 'telegram',
                    '--chat-id', str(target['chat_id']), '--delivery-mode', mode,
                    # the team's own gateway profile delivers it; without this the subscription belongs to "default"
                    # and nobody wakes the Supervisor (found on the server: a brainstorm synthesis that woke no one)
                    '--notifier-profile', target.get('profile') or team.cfg.get('profile', team.name)]
            for key, flag in (('thread_id', '--thread-id'), ('chat_type', '--chat-type'), ('user_id', '--user-id')):
                if target.get(key):
                    argv += [flag, str(target[key])]
            subprocess.run(argv, capture_output=True, timeout=30)

    @tool_only_team
    def brainstorm(args, **kw):
        question = (args.get('question') or '').strip()
        n = int(args.get('participants') or SWARM_DEFAULT)
        default_models, default_synth = swarm_defaults(team)
        models = [m.strip() for m in (args.get('models') or default_models) if str(m).strip()]
        angles = [a.strip() for a in (args.get('angles') or []) if str(a).strip()]
        if not question:
            return json.dumps({'error': 'question is required'})
        if not 2 <= n <= SWARM_MAX:
            return json.dumps({'error': 'participants: 2 to %d (the synthesis must read all answers at once)' % SWARM_MAX})
        refusal = new_work_refusal(team)
        if refusal:
            return json.dumps({'error': refusal})
        limits = {name: c['limit'] for name, c in agents.configured().items() if c['limit'] > 0}
        if n > SWARM_CONFIRM and not args.get('confirmed'):
            waves = -(-n // max(1, sum(limits.values())))
            return json.dumps({'needs_confirmation': True, 'estimate': (
                '%d participant runs + 1 synthesis, about %d waves at this host\'s limits (%s); each run is one model '
                'turn of subscription quota. Quota now: %s' % (n, waves, ', '.join('%s %d' % kv for kv in limits.items()),
                                                               quota.summary().replace('\n', '; '))),
                'next': 'tell the owner this estimate and call brainstorm again with confirmed=true only after a yes'})
        key = 'bs-%d' % int(time.time())
        board, repo = team.cfg['board'], team.cfg['repo']

        def create(title, body, model, parents=()):
            argv = ['hermes', 'kanban', '--board', board, 'create', title, '--body-file', '-', '--assignee',
                    'cli-' + model.split(':')[0] if model.split(':')[0] in agents.DRIVERS else 'cli-any',
                    '--model', model, '--skill', 'brainstorm', '--workspace', 'dir:' + repo, '--max-retries', '1',
                    '--idempotency-key', '%s-%s' % (key, title[:40]), '--json']
            for parent in parents:
                argv += ['--parent', parent]
            r = subprocess.run(argv, input=body, capture_output=True, text=True, timeout=60)
            return json.loads(r.stdout)['id'] if r.returncode == 0 else None

        def participant(i):
            angle = angles[i % len(angles)] if angles else None
            body = ('Brainstorm participant %d of %d. Question:\n%s\n\n%sAnswer independently (you cannot see the '
                    'others): your best ideas or hypotheses, ranked; the reasoning or evidence for each; how to test it; '
                    'what would prove you wrong; your confidence. At most ~400 words.'
                    % (i + 1, n, question, ('Your angle: %s\n\n' % angle) if angle else ''))
            return create('Brainstorm %d/%d: %s' % (i + 1, n, question[:60]), body, models[i % len(models)])

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(8) as pool:
            ids = [cid for cid in pool.map(participant, range(n)) if cid]
        if not ids:
            return json.dumps({'error': 'could not create the participant cards'})
        synth = create('Brainstorm synthesis: %s' % question[:60], (
            'Synthesize the answers of the %d independent participants above (the parent tasks) to:\n%s\n\nGive: the '
            'strongest ideas with who supports them, where participants agree and disagree and why, what is new or '
            'surprising, the 3-5 hypotheses or options worth pursuing with concrete next steps, and open questions. '
            'Weigh arguments, not votes. At most ~700 words.' % (len(ids), question)),
            args.get('synthesizer') or default_synth, ids)
        if not synth:   # participants without a synthesis would run for nothing and wake nobody
            for cid in ids:
                subprocess.run(['hermes', 'kanban', '--board', board, 'archive', cid], capture_output=True, timeout=30)
            return json.dumps({'error': 'could not create the synthesis card; the participant cards were archived'})
        subscribe_wake(synth)              # one wake-up for the result, none per participant
        mix = {}
        for i in range(len(ids)):
            mix[models[i % len(models)]] = mix.get(models[i % len(models)], 0) + 1
        return json.dumps({'participants': len(ids), 'models': mix, 'synthesis_card': synth,
                           'note': 'runs %d at a time at most; you are woken when the synthesis is done'
                                   % sum(limits.values())})

    ctx.register_tool('brainstorm', 'roster', {
        'name': 'brainstorm',
        'description': ('A swarm of independent think-only agents on one question, then a synthesis: e.g. 10 '
                        'participants (the default, at most %d) over several models (models: "<agent>" or "<agent>:<model>" '
                        'with this host\'s agents, by default the host\'s brainstorm setting; '
                        'assigned round-robin), optional angles (one per participant, cycled). Participants read the '
                        'project and search the web but change nothing. More than %d participants needs the owner\'s yes: '
                        'call first, show the estimate, call again with confirmed=true.' % (SWARM_MAX, SWARM_CONFIRM)),
        'parameters': {'type': 'object', 'properties': {
            'question': {'type': 'string'}, 'participants': {'type': 'integer'},
            'models': {'type': 'array', 'items': {'type': 'string'}},
            'angles': {'type': 'array', 'items': {'type': 'string'}},
            'synthesizer': {'type': 'string'}, 'confirmed': {'type': 'boolean'}}, 'required': ['question']}},
        brainstorm, description='Brainstorm swarm')

    @only_team
    def on_tool(tool_name=None, args=None, **kw):
        args = args or {}
        if tool_name == 'git_push':
            source = (args.get('source') or '').strip()
            ok, why = team.authorize_push(source, (args.get('target') or source).strip())
            return None if ok else {'action': 'block', 'message': 'git_push refused: ' + why}
        if not tool_name or not tool_name.startswith('kanban_'):
            return None
        if tool_name == 'kanban_block' and (args.get('task_id') or args.get('id')):
            team.note_self_block(args.get('task_id') or args.get('id'))  # its own wake-up is not news
        patch = {'board': team.cfg['board']} if args.get('board') != team.cfg['board'] else {}  # never another team's board
        if tool_name == 'kanban_create':
            refusal = new_work_refusal(team)
            if refusal:
                return {'action': 'block', 'message': refusal}
            assignee = args.get('assignee') or 'cli-any'
            if assignee not in LANES:
                return {'action': 'block', 'message': 'Worker tasks must be assigned to one of %s (the official agent '
                        'CLIs); roles go in skills, e.g. skills=["critic"].' % ', '.join(LANES)}
            patch.update(assignee=assignee)
            # The lane runner makes the card's git worktree in the team folder; Hermes would put one inside the project.
            if args.get('workspace_kind') != 'scratch' or args.get('workspace_path'):
                patch.update(workspace_kind='scratch', workspace_path=None)
        return {'action': 'modify', 'args': patch} if patch else None

    @only_team
    def after_tool(tool_name=None, result=None, **kw):
        """Card events wake the Supervisor without a passive Telegram message per card (it reports what matters)."""
        if tool_name != 'kanban_create':
            return
        try:
            cid = json.loads(result).get('id') or json.loads(result).get('task_id')
        except (TypeError, ValueError, AttributeError):
            return
        subscribe_wake(cid)

    @only_team
    def after_compaction(session_id=None, **kw):
        team.update_supervisor(core_shown={})   # the summary may have dropped it: show it again next turn

    ctx.register_hook('post_compaction', after_compaction)
    ctx.register_hook('post_gateway_admission', on_admission)
    ctx.register_hook('pre_llm_call', on_llm_call)
    ctx.register_hook('post_llm_call', after_llm_call)
    ctx.register_hook('post_api_request', after_api_request)
    ctx.register_hook('api_request_error', on_api_error)
    ctx.register_hook('pre_tool_call', on_tool)
    ctx.register_hook('post_tool_call', after_tool)

    # ------------------------------------------------------------------ model-free emergency commands
    def work_command(raw_args='', **kw):
        if not team:
            return 'This profile is not an agent-roster team.'
        parts = (raw_args or '').lower().split()
        usage = ('Usage: /work [status] | pause | resume | stop | extend HOURS | backup on|off\n'
                 'pause/resume: all worker cards of this team; stop: finish the work session and stop its cards.')
        if not parts or parts == ['status']:
            pass
        elif parts in (['pause'], ['resume']):
            backup.session_action(team, parts[0])
        elif parts == ['stop']:
            if not team.session().get('active'):
                return 'No active work session.\n\n' + usage
            backup.session_action(team, 'finish', None, 'stopped by the owner with /work stop')
            team.journal('owner', '/work stop: work session finished, running and queued cards stopped')
        elif parts[0] == 'extend' and len(parts) == 2:
            try:
                hours = float(parts[1].replace(',', '.').rstrip('h'))
            except ValueError:
                hours = 0
            if not 0 < hours <= 168:
                return 'extend needs a number of hours, e.g. /work extend 2\n\n' + usage
            if not team.session().get('active'):
                return 'No active work session.\n\n' + usage
            backup.session_action(team, 'extend', hours)
        elif parts[0] == 'backup' and len(parts) == 2 and parts[1] in ('on', 'off'):  # force or release the backup
            on = parts[1] == 'on'
            team.mark_supervisor_down(time.time() + 3600 * 12 if on else 0)
            return ('Backup Supervisor ON: messages go to %s until "/work backup off".' % ', '.join(agents.backups())
                    if on else 'Backup Supervisor OFF: the Supervisor handles messages again.')
        else:
            return usage
        return status_line(team).replace('[roster] ', '') + '\n\nQuota:\n' + quota.summary()

    ctx.register_command('work', handler=work_command, description='Work session: status | pause | resume | stop | extend N | backup on|off',
                         args_hint='status|pause|resume|stop|extend N|backup on|off', busy_policy='dispatch')
    def gpu_command(raw_args='', **kw):
        if not team:
            return 'This profile is not an agent-roster team.'
        from roster import gpu
        return gpu.command(team.name, raw_args or '')

    ctx.register_command('gpu', handler=gpu_command, busy_policy='dispatch',
                         args_hint='[ssh -p PORT user@host | add NAME ssh ... | remove NAME]',
                         description="The team's GPU machines: list, add or replace (paste the ssh command), remove")
    ctx.register_command('quota', handler=lambda raw_args='', **kw: quota.summary(),
                         description='Subscription quota of all agent CLIs', busy_policy='dispatch')
