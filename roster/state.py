"""Shared team state: registry, work session, roles, project memory, journal, owner grants.

Used by the Hermes plugin (gateway process), the lane runner and the backup Supervisor, so all of them see
the same files under ~/.agent-roster and the team repository.
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path

from . import quota

CORE_CHARS = 2000              # the Core of the project memory, in every Supervisor turn and every worker prompt
GRANT_WINDOW = 20 * 60          # plan approval in supervised mode
PUSH_WINDOW = 10 * 60           # a push request or confirmation is valid this long, and for one push only
# Owner intent, recognised only on genuine inbound messages (never on Kanban wakes or tool output). Only imperative
# requests count: "запушьте в master", "push to main", "сделай пуш"; not "I pushed", "push-уведомления", questions.
PUSH_INTENT = re.compile(r'(?<![\w-])(?:(?:за|от)?пуш(?:ь|ьте|ни|ните|ить|им)|(?:git\s+)?push)(?![\w-])|'
                         r'сдела\w*\s+(?:git\s+)?(?:push|пуш)(?![\w-])', re.I)
# A plain yes confirms a push the Supervisor proposed ("так" (uk) and "go" only as the whole message).
YES_WORDS = (r"(?:да|ага|ок|окей|ok|okay|yes|yep|yeah|yup|sure|go\s+ahead|do\s+it|approve\w*|agreed|sounds\s+good|lgtm|"
             r"одобр\w*|соглас\w*|подтвержда\w*|давай\w*|поехали|запуска\w*|конечно|ja|oui|sí|\+|👍)")
YES = re.compile(r'^\s*(?:%s|go|так)(?:\s+please)?[\s.!,)]*(?:%s[\s.!,]*)*$' % (YES_WORDS, YES_WORDS), re.I)
# Words that put the whole message on hold, wherever they are ("push to main, but wait for the tests").
CANCEL = re.compile(r"подожд\w*|пока\s+не\b|не\s+(?:запуска\w*|начина\w*|старту\w*|делай\w*)|отмен\w*|\bwait\b|"
                    r"\bhold\s+(?:on|off)\b|\bnot\s+yet\b|\bcancel\w*|don'?t\s+(?:start|run|launch|do)\b|do\s+not", re.I)
CLAUSES = re.compile(r'[,;:]|\s(?:and|but|then|и|но|а|потом|затем)\s', re.I)
BRANCH_AFTER = re.compile(r'(?:\b(?:в|во|на|to|into|onto)\s+(?:ветк\w*\s+|branch\s+)?|\borigin/)[`"«\']?'
                          r'([A-Za-z0-9][A-Za-z0-9._/-]{0,100})', re.I)
NOT_BRANCH = {'origin', 'remote', 'github', 'gitlab', 'репозиторий', 'репо', 'удаленный', 'удалённый', 'ветку', 'branch'}
NEGATION = re.compile(r'\b(?:не|нельзя|запрещ\w*|отмен\w*|стоп|подожди\w*|пока\s+не|don\'?t|do\s+not|never|no|stop|wait|hold)\b', re.I)


def home():
    return quota.HOME


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def write_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name('.%s.%d.tmp' % (path.name, os.getpid()))
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False)); os.replace(tmp, path)


@contextmanager
def locked(path):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path) + '.lock', 'w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def push_target(text):
    """The remote branch named in a push request ('запушьте в master', 'push to release/1.2'), or None."""
    m = PUSH_INTENT.search(text or '')
    if not m:
        return None
    for b in BRANCH_AFTER.finditer(text[m.start():]):
        name = b.group(1).rstrip('.,;:!?)»"\'`')
        name = name[len('origin/'):] if name.lower().startswith('origin/') else name
        if name.lower() not in NOT_BRANCH and not re.fullmatch(r'[а-яё]+', name, re.I):
            return name
    return None


def push_requested(text):
    """An imperative push request from the owner, not a refusal, a question or a report quoted in a wake-up.
    A negation counts in the push's own clause ("stop the experiments and push to main" is a request,
    "don't push yet" is not); words that put everything on hold count anywhere."""
    text = (text or '').strip()
    if not text or text.startswith('[kanban]') or CANCEL.search(text):
        return False
    for sentence in re.findall(r'[^.!?\n]+[.!?]*', text):
        if sentence.rstrip().endswith('?'):
            continue
        if any(PUSH_INTENT.search(c) and not NEGATION.search(c) for c in CLAUSES.split(sentence)):
            return True
    return False


def plain_yes(text):
    """A short, unambiguous yes ("Да", "ок, запускай", "go ahead") with no negation and no other instruction."""
    text = (text or '').strip()
    return len(text) <= 40 and bool(YES.match(text)) and not NEGATION.search(text) and not PUSH_INTENT.search(text)


class Team:
    def __init__(self, name):
        self.name = name
        self.cfg = read_json(home() / 'teams' / (name + '.json'), {}) or {}
        self.dir = home() / 'teams' / name

    def __bool__(self):
        return bool(self.cfg)

    # ---------------------------------------------------------- work session
    @property
    def session_path(self):
        return home() / 'sessions' / (self.name + '.json')

    def session(self):
        return read_json(self.session_path, {}) or {}

    def update(self, **changes):
        with locked(self.session_path):
            s = self.session(); s.update(changes); write_json(self.session_path, s); return s

    def approval_mode(self):
        return self.session().get('approval') or self.cfg.get('approval', 'autonomous')

    # ---------------------------------------------------------- roles
    def roles(self):
        """{name: {'description', 'models': [(cli, model|None)], 'session': 'stateless'|'stateful', 'text'}}"""
        out = {}
        for f in sorted((Path(self.cfg.get('team_dir', '')) / 'roles').glob('*.md')):
            out[f.stem] = parse_role(f.read_text())
        return out

    # ---------------------------------------------------------- memory and journal
    @property
    def memory_path(self):
        return Path(self.cfg.get('team_dir', str(self.dir))) / 'memory' / 'PROJECT.md'

    def memory(self):
        try:
            return self.memory_path.read_text()
        except OSError:
            return ''

    def memory_core(self, limit=None):
        """The '## Core' section (or the head) of the project memory, injected into every turn and worker."""
        text = self.memory()
        m = re.search(r'^## Core[^\n]*\n(.*?)(?=^## |\Z)', text, re.S | re.M)
        core = (m.group(1) if m else text).strip()
        limit = limit or CORE_CHARS
        return core if len(core) <= limit else core[:limit] + '\n[…full memory: %s]' % self.memory_path

    def memory_for_reading(self, log_chars=8000):
        """The memory for the project_memory tool: everything but the Log in full, the Log's most recent part."""
        text = self.memory()
        head, sep, log = text.partition('\n## Log')
        if sep and len(log) > log_chars:
            log = '\n[… older log entries in %s]\n' % self.memory_path + log[-log_chars:].split('\n', 1)[-1]
        return head + sep + log

    def rewrite_memory(self, text):
        with locked(self.memory_path):
            self.memory_path.parent.mkdir(parents=True, exist_ok=True)
            if self.memory_path.exists():   # one step back if a rewrite lost something
                self.memory_path.with_suffix('.md.bak').write_text(self.memory())
            self.memory_path.write_text(text)

    def remember(self, text, section='Log'):
        """Append a dated entry under a section of the project memory."""
        text = text.strip()
        if not text:
            return
        with locked(self.memory_path):
            current = self.memory() or '# Project memory\n\n## Core\n\n## Decisions\n\n## Log\n'
            entry = '- %s %s\n' % (time.strftime('%Y-%m-%d'), text.replace('\n', ' '))
            header = '## %s' % section
            if header not in current:
                current = current.rstrip('\n') + '\n\n%s\n' % header
            head, _, tail = current.partition(header)
            nxt = tail.find('\n## ')
            body, rest = (tail, '') if nxt < 0 else (tail[:nxt + 1], tail[nxt + 1:])
            self.memory_path.parent.mkdir(parents=True, exist_ok=True)
            self.memory_path.write_text(head + header + body.rstrip('\n') + '\n' + entry + ('\n' + rest if rest else ''))

    def journal(self, who, text, **extra):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / 'journal.jsonl', 'a') as f:
            f.write(json.dumps({'t': time.time(), 'who': who, 'text': (text or '')[:3000], **extra}, ensure_ascii=False) + '\n')

    def journal_tail(self, n=30, since=0.0):
        try:
            lines = (self.dir / 'journal.jsonl').read_text().splitlines()[-400:]
        except OSError:
            return []
        rows = [json.loads(l) for l in lines if l.strip()]
        return [r for r in rows if r['t'] > since][-n:]

    # ---------------------------------------------------------- push: one-time authorization of one operation
    # A genuine owner message asking for a push opens a request bound to the branch it names. Without a branch the
    # Supervisor must propose one exact operation (source -> origin/target) and the owner must confirm it. A request
    # authorizes exactly one successful push and expires after PUSH_WINDOW.
    @property
    def push_path(self):
        return self.dir / 'push.json'

    def request_push(self, text):
        with locked(self.push_path):
            write_json(self.push_path, {'requested_at': time.time(), 'request': text[:300], 'target': push_target(text),
                                        'proposed': None, 'confirmed_at': None, 'used': False})

    def push_state(self):
        r = read_json(self.push_path, {}) or {}
        if not r or r.get('used'):
            return None
        last = max(r.get('requested_at', 0), r.get('confirmed_at') or 0)
        return r if time.time() - last < PUSH_WINDOW else None

    def confirm_push(self):
        """Owner's 'yes' to the exact operation the Supervisor proposed."""
        with locked(self.push_path):
            r = self.push_state()
            if r and r.get('proposed') and not r.get('confirmed_at'):
                r['confirmed_at'] = time.time(); write_json(self.push_path, r)
                return True
        return False

    def authorize_push(self, source, target, propose=True):
        """(True, '') if this exact push is authorized now; else (False, what to do)."""
        with locked(self.push_path):
            return self._authorize_push(source, target, propose)

    def run_push(self, source, target, push_fn):
        """Authorize, run and consume atomically: one request can never yield two pushes, even in parallel."""
        with locked(self.push_path):
            ok, why = self._authorize_push(source, target, True)
            if not ok:
                return False, why
            ok, output = push_fn()
            if ok:
                r = read_json(self.push_path, {}) or {}
                r['used'] = True; write_json(self.push_path, r)
            return ok, output

    def _authorize_push(self, source, target, propose):
        if True:
            r = self.push_state()
            if not r:
                return False, ('no open push request: push only when the owner explicitly asks for it; a request allows '
                               'one push within %d minutes' % (PUSH_WINDOW // 60))
            if r.get('target'):
                if target != r['target']:
                    return False, 'the owner asked to push to %r, not %r' % (r['target'], target)
                return True, ''
            op = {'source': source, 'target': target}
            if r.get('confirmed_at'):
                if r.get('proposed') == op:
                    return True, ''
                return False, 'the owner confirmed only "push %(source)s -> origin/%(target)s"' % r['proposed']
            if propose:
                r.update(proposed=op, confirmed_at=None); write_json(self.push_path, r)
            return False, ('the owner did not name the branch: ask them to confirm exactly "push %s -> origin/%s" '
                           'and call again after their yes' % (source, target))

    def consume_push(self):
        with locked(self.push_path):
            r = read_json(self.push_path, {}) or {}
            r['used'] = True; write_json(self.push_path, r)

    def note_self_block(self, card_id):
        """The Supervisor (or its backup) stopped this card itself: its 'blocked' wake-up is not news."""
        with locked(self.dir / 'self_blocked.json'):
            blocked = read_json(self.dir / 'self_blocked.json', {}) or {}
            blocked[card_id] = time.time(); write_json(self.dir / 'self_blocked.json', blocked)

    # ---------------------------------------------------------- owner grants (plan approval)
    def grant(self, kind):
        with locked(self.dir / 'grants.json'):
            g = read_json(self.dir / 'grants.json', {}) or {}
            g[kind] = time.time(); write_json(self.dir / 'grants.json', g)

    def granted(self, kind, window=GRANT_WINDOW):
        g = read_json(self.dir / 'grants.json', {}) or {}
        return time.time() - g.get(kind, 0) < window

    def revoke(self, kind):
        with locked(self.dir / 'grants.json'):
            g = read_json(self.dir / 'grants.json', {}) or {}
            g.pop(kind, None); write_json(self.dir / 'grants.json', g)

    # ---------------------------------------------------------- Supervisor availability
    def supervisor_down_until(self):
        """The Supervisor's agent is out: observed quota or a recent usage-limit failure."""
        from . import agents
        mark = (read_json(self.dir / 'supervisor.json', {}) or {}).get('down_until', 0)
        sup = agents.supervisor()
        until = max(mark, (quota.exhausted_until(sup) if sup else 0) or 0)
        if self.cfg.get('supervisor', {}).get('force_backup'):
            until = time.time() + 600
        return until if until > time.time() else None

    def mark_supervisor_down(self, until, keep_marked_at=False):
        with locked(self.dir / 'supervisor.json'):
            mark = read_json(self.dir / 'supervisor.json', {}) or {}
            mark.update(down_until=until)                          # keeps last_turn: the catch-up point
            if not keep_marked_at:
                mark.update(marked_at=time.time())
            write_json(self.dir / 'supervisor.json', mark)

    def supervisor_answered(self):
        with locked(self.dir / 'supervisor.json'):
            mark = read_json(self.dir / 'supervisor.json', {}) or {}
            mark.update(last_turn=time.time(), down_until=0)
            write_json(self.dir / 'supervisor.json', mark)

    def supervisor_state(self):
        return read_json(self.dir / 'supervisor.json', {}) or {}

    def update_supervisor(self, **changes):
        with locked(self.dir / 'supervisor.json'):
            mark = read_json(self.dir / 'supervisor.json', {}) or {}
            mark.update(changes); write_json(self.dir / 'supervisor.json', mark)

    def notify_target(self):
        return self.session().get('notify') or self.cfg.get('notify') or {}


LANGUAGE_NAMES = {'en': 'English', 'ru': 'Russian', 'de': 'German', 'fr': 'French', 'es': 'Spanish', 'it': 'Italian',
                  'pt': 'Portuguese', 'uk': 'Ukrainian', 'zh': 'Chinese', 'ja': 'Japanese', 'ko': 'Korean', 'tr': 'Turkish'}


def languages(cfg):
    """(owner, internal) language names. Owner: what the owner reads; internal: cards, reports, memory, commits."""
    lang = cfg.get('language') or {}
    def name(code, default):
        code = (code or default).strip()
        return LANGUAGE_NAMES.get(code.lower(), code)
    return name(lang.get('owner'), 'en'), name(lang.get('internal'), 'en')


# The few messages the harness itself sends to the owner (everything else is written by the Supervisor in the owner's
# language). Languages without an entry get English.
NOTICES = {
    'backup': {'en': '⏳ The Supervisor\'s model is unavailable right now: the backup Supervisor is answering.',
               'ru': '⏳ Основная модель Supervisor сейчас недоступна: отвечает резервный Supervisor.'},
    'not_done': {'en': '⚠ Not done: ', 'ru': '⚠ Не выполнено: '},
    'deadline': {'en': '⏰ The work session reached its deadline: no new tasks start; the final report follows.',
                 'ru': '⏰ Время рабочей сессии вышло: новые задачи не запускаются, скоро будет итоговый отчёт.'},
    'auto_finished': {'en': '⏹ The work session was finished automatically after the deadline; unfinished tasks were '
                            'stopped (their work is saved on their branches).',
                      'ru': '⏹ Рабочая сессия завершена автоматически после дедлайна; незаконченные задачи остановлены '
                            '(их работа сохранена в их ветках).'},
    'paused_idle': {'en': '⏸ The work session is paused: nothing was being done. Write what to do next, or /work resume.',
                    'ru': '⏸ Рабочая сессия на паузе: ничего не выполнялось. Напишите, что делать дальше, или /work resume.'},
    'all_down': {'en': 'All Supervisor models are unavailable (%s). Work continues on running cards; I will resume when '
                       'quota resets.',
                 'ru': 'Все модели Supervisor недоступны (%s). Уже запущенные задачи продолжаются; я вернусь, когда '
                       'восстановится квота.'},
}


def notice(cfg, key):
    owner = ((cfg.get('language') or {}).get('owner') or 'en').lower()
    return NOTICES[key].get(owner, NOTICES[key]['en'])


def parse_role(text):
    meta, body = {}, text
    m = re.match(r'^---\n(.*?)\n---\n?(.*)$', text, re.S)
    if m:
        body = m.group(2)
        for line in m.group(1).splitlines():
            if ':' in line:
                k, v = line.split(':', 1); meta[k.strip()] = v.strip()
    description = meta.get('description') or next((l.strip('# ').strip() for l in body.splitlines() if l.strip()), '')
    models, warnings = [], []
    for item in filter(None, (x.strip() for x in meta.get('models', '').split(','))):
        cli, _, model = item.partition(':')
        from . import agents
        if cli in agents.DRIVERS:
            models.append((cli, model or None))      # CLIs this host does not have are skipped where used
        else:
            warnings.append('unknown CLI %r in models (use %s, optionally cli:model)' % (cli, ', '.join(agents.DRIVERS)))
    session = meta.get('session', 'stateless').lower()
    if session not in ('stateful', 'stateless'):
        warnings.append('session must be stateful or stateless, not %r' % session)
    effort = meta.get('effort', '').strip().lower() or None
    if effort and effort not in ('low', 'medium', 'high', 'xhigh', 'max'):
        warnings.append('effort must be low, medium, high, xhigh or max, not %r' % effort); effort = None
    return {'description': description, 'models': models, 'text': body.strip(), 'warnings': warnings, 'effort': effort,
            'session': 'stateful' if session == 'stateful' else 'stateless'}


def all_teams():
    return [Team(p.stem) for p in sorted((home() / 'teams').glob('*.json'))]
