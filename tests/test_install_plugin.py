"""Installer against real `hermes profile install/update`; plugin hooks and the authorized push path."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from support import slow  # noqa: E402
from roster import install, quota  # noqa: E402

CLAUDE_PLUGIN = Path.home() / '.hermes/plugins/claude-subscription-directsdk-experimental'


def git(cwd, *args, env=None):
    return subprocess.run(['git', '-c', 'user.name=o', '-c', 'user.email=o@l', *args], cwd=cwd, capture_output=True,
                          text=True, env=env)


def load_plugin():
    spec = importlib.util.spec_from_file_location('agent_roster_plugin', ROOT / 'plugin/agent-roster/__init__.py')
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod


class FakeCtx:
    def __init__(self, profile):
        self.profile_name = profile; self.tools = {}; self.hooks = {}; self.commands = {}
    def register_tool(self, name, toolset, schema, handler, **kw): self.tools[name] = handler
    def register_hook(self, name, fn): self.hooks[name] = fn
    def register_command(self, name, handler, **kw): self.commands[name] = handler


@slow
@unittest.skipUnless(shutil.which('hermes') and (CLAUDE_PLUGIN / 'plugin.yaml').exists(), 'hermes + Claude provider plugin needed')
class InstallTests(unittest.TestCase):
    def test_team_repo_becomes_a_working_hermes_profile(self):
        d = Path(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, d, True)
        if True:
            (d / 'hermes').mkdir(); (d / 'hermes/config.yaml').write_text('auth: {adopt_external_logins: false}\n')
            shutil.copytree(ROOT / 'templates/team', d / 'team'); (d / 'example').mkdir()
            shutil.copytree(ROOT / 'templates/roles', d / 'team/roles')
            c = json.loads((d / 'team/team.json').read_text())
            self.assertEqual(c['language'], {'owner': 'en', 'internal': 'en'})        # public template: English
            c.update(name='example', project='../example', language={'owner': 'ru', 'internal': 'en'})
            (d / 'team/team.json').write_text(json.dumps(c))
            git(d / 'example', 'init', '-q'); git(d / 'example', 'commit', '-q', '--allow-empty', '-m', 'i')
            env = {'HERMES_HOME': str(d / 'hermes'), 'AGENT_ROSTER_HOME': str(d / 'roster')}
            with mock.patch.dict(os.environ, env), mock.patch.object(install, 'HOME', d / 'roster'):
                out = install.install(d / 'team', CLAUDE_PLUGIN)
                profile = Path(out['profile_home'])
                (profile / '.env').write_text('TELEGRAM_BOT_TOKEN=keep-me\n')
                with open(d / 'team/SOUL.md', 'a') as f:
                    f.write('\nRule added later.\n')
                install.install(d / 'team', CLAUDE_PLUGIN)                       # update path
                tools = subprocess.run(['hermes', '-p', 'example', 'tools', 'list', '--platform', 'telegram'],
                                       capture_output=True, text=True, timeout=120).stdout
                plugins = subprocess.run(['hermes', '-p', 'example', 'plugins', 'list'], capture_output=True, text=True,
                                         timeout=120).stdout
            soul = (profile / 'SOUL.md').read_text(); config = (profile / 'config.yaml').read_text()
            self.assertIn('Rule added later.', soul); self.assertIn('`critic`:', soul); self.assertIn('work_session', soul)
            self.assertEqual((profile / '.env').read_text(), 'TELEGRAM_BOT_TOKEN=keep-me\n')
            self.assertIn('extra_usage: stop', config); self.assertIn('adopt_external_logins: false', config)
            self.assertIn('compression:\n  threshold_tokens: 150000', config)       # compact long before 1M tokens
            self.assertIn('background_review:\n    enabled: false', config)
            self.assertIn('nudge_interval: 0', config)
            self.assertIn('Write to the owner in Russian only', soul)               # owner-facing language
            self.assertIn('Everything internal is in English', soul)                # internal language
            self.assertIn('display:\n  language: ru', config)                       # Hermes' own notices
            self.assertIn('"*git*push*"', config); self.assertIn(str(d / 'example'), config)
            self.assertRegex(tools, r'enabled\s+roster'); self.assertRegex(tools, r'enabled\s+kanban')
            self.assertRegex(tools, r'disabled\s+delegation')
            self.assertRegex(tools, r'disabled\s+terminal'); self.assertRegex(tools, r'disabled\s+code_execution')
            self.assertRegex(plugins, r'agent-roster\s+│\s+enabled')
            self.assertEqual(sorted(p.name for p in (d / 'example').iterdir()), ['.git'])   # nothing in the project
            self.assertIn('worktrees/', (d / 'team/.gitignore').read_text())
            reg = json.loads((d / 'roster/teams/example.json').read_text())
            self.assertEqual(reg['board'], 'example'); self.assertNotIn('order', reg)          # follows the host's agents
            self.assertTrue((d / 'team/memory/PROJECT.md').exists())                  # long-term project memory
            self.assertIn('(models: gemini, claude:opus, codex); stateful', soul)     # role priorities shown
            # A second project on the same host: its own profile, board, repository and settings.
            shutil.copytree(ROOT / 'templates/team', d / 'team2'); (d / 'other').mkdir()
            shutil.copytree(ROOT / 'templates/roles', d / 'team2/roles')
            git(d / 'other', 'init', '-q'); git(d / 'other', 'commit', '-q', '--allow-empty', '-m', 'i')
            c2 = json.loads((d / 'team2/team.json').read_text()); c2.update(name='other', project='../other', approval='supervised')
            (d / 'team2/team.json').write_text(json.dumps(c2))
            with mock.patch.dict(os.environ, env), mock.patch.object(install, 'HOME', d / 'roster'):
                install.install(d / 'team2', CLAUDE_PLUGIN)
                boards = subprocess.run(['hermes', 'kanban', 'boards', 'list'], capture_output=True, text=True, timeout=60).stdout
            reg2 = json.loads((d / 'roster/teams/other.json').read_text())
            other = os.path.realpath(d / 'other')
            self.assertEqual((reg2['board'], reg2['repo'], reg2['approval']), ('other', other, 'supervised'))
            self.assertIn('example', boards); self.assertIn('other', boards)
            self.assertIn(other, (d / 'hermes/profiles/other/config.yaml').read_text())
            self.assertNotIn(other, config)


class PluginTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); d = Path(self.tmp.name)
        for target, value in ((quota, 'HOME'), (quota, 'SNAPSHOT')):
            p = mock.patch.object(target, value, d / 'roster' if value == 'HOME' else d / 'roster/quota.json')
            p.start(); self.addCleanup(p.stop)
        self.remote = d / 'remote.git'; git(d, 'init', '-q', '--bare', str(self.remote))
        self.repo = d / 'repo'; self.repo.mkdir(); git(self.repo, 'init', '-q'); git(self.repo, 'commit', '-q', '--allow-empty', '-m', 'i')
        git(self.repo, 'remote', 'add', 'origin', str(self.remote))
        self.trees = d / 'team' / 'worktrees'
        install.prepare_repo(self.repo, self.trees)
        (d / 'team/roles').mkdir(parents=True)
        (d / 'roster/teams').mkdir(parents=True)
        (d / 'roster/config.json').write_text(json.dumps({                  # this host's agents
            'agents': ['claude', 'codex', 'gemini'], 'brainstorm': {'models': ['codex', 'gemini', 'claude:sonnet']}}))
        self.reg = {'name': 'lab', 'board': 'lab', 'repo': str(self.repo), 'team_dir': str(d / 'team'),
                    'supervisor': {'model': 'opus', 'fallback_models': ['sonnet']}}
        (d / 'roster/teams/lab.json').write_text(json.dumps(self.reg))
        self.mod = load_plugin(); self.ctx = FakeCtx('lab'); self.mod.register(self.ctx)
        self.team = self.mod.state.Team('lab')
        self.env = {**os.environ, 'AGENT_ROSTER_HOME': str(d / 'roster')}
        p = mock.patch.dict(os.environ, {'AGENT_ROSTER_HOME': str(d / 'roster')}); p.start(); self.addCleanup(p.stop)

    def tool(self, name, args, **kw):
        return json.loads(self.ctx.tools[name](args, **kw))

    def owner_says(self, text):
        return self.ctx.hooks['post_gateway_admission'](session_key='chat', platform='telegram', text=text,
                                                        source={'chat_id': '42', 'chat_type': 'dm', 'user_id': '42'})

    def test_kanban_calls_are_pinned_to_the_team_board_with_worker_defaults(self):
        r = self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={'title': 't', 'skills': ['critic']})
        self.assertEqual(r, {'action': 'modify', 'args': {'board': 'lab', 'assignee': 'cli-any', 'workspace_kind': 'scratch',
                                                          'workspace_path': None}})   # the runner makes the worktree
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={'assignee': 'reviewer'})['action'], 'block')
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_block', args={'task_id': 't_1'})['args'], {'board': 'lab'})

    def test_work_session_memory_and_status_reach_every_turn(self):
        self.assertIn('8h59m left', self.tool('work_session', {'action': 'start', 'goal': 'Prove H2', 'hours': 9})['status'])
        self.tool('project_memory', {'action': 'remember', 'section': 'Core', 'text': 'Baseline loss is 2.31 at 10k steps'})
        ctx = self.ctx.hooks['pre_llm_call'](session_id='s', user_message='how is it going?', platform='telegram')['context']
        self.assertIn('Prove H2', ctx); self.assertIn('Baseline loss is 2.31', ctx)
        # Hermes keeps injected context in the conversation: the memory core is not repeated every turn ...
        turn = lambda sid='s': self.ctx.hooks['pre_llm_call'](session_id=sid, user_message='next', platform='telegram')['context']
        self.assertNotIn('Baseline loss', turn()); self.assertIn('Prove H2', turn())     # the status line is
        self.tool('project_memory', {'action': 'remember', 'section': 'Core', 'text': 'Loss 2.10 with warmup'})
        self.assertIn('project memory · core · updated', turn()); self.assertNotIn('Loss 2.10', turn())
        self.ctx.hooks['post_compaction'](session_id='s')
        self.assertIn('Loss 2.10', turn())                                                 # ... until compaction
        self.assertIn('Baseline loss', turn('new-conversation'))
        for i in range(400):                                                   # a long log: read keeps Core and the end
            self.team.remember('experiment %d done' % i)
        read = self.tool('project_memory', {'action': 'read'})['memory']
        self.assertIn('Loss 2.10 with warmup', read); self.assertIn('experiment 399', read)
        self.assertNotIn('experiment 3 done', read); self.assertIn('older log entries', read)
        before = self.team.memory()
        self.assertTrue(self.tool('project_memory', {'action': 'rewrite', 'text': '# Project memory\n\n## Core\n- x\n'})['ok'])
        self.assertEqual(self.team.memory_path.with_suffix('.md.bak').read_text(), before)
        self.tool('work_session', {'action': 'pause'})
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'block')
        self.tool('work_session', {'action': 'resume'})
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'modify')
        self.assertIn('error', self.tool('work_session', {'action': 'wait', 'minutes': 90}))   # needs a reason
        self.assertIn('waiting until', self.tool('work_session', {'action': 'wait', 'minutes': 90,
                                                                  'reason': 'GPU run'})['status'])
        self.assertIn('Usage: /work', self.ctx.commands['work']('pasue'))
        self.assertIn('extend needs a number', self.ctx.commands['work']('extend two'))
        self.ctx.commands['work']('stop')
        self.assertFalse(self.team.session()['active'])
        self.assertIn('No active work session', self.ctx.commands['work']('stop'))
        self.assertIn('PAUSED by the owner', self.ctx.commands['work']('pause'))       # visible without a session
        self.assertNotIn('PAUSED', self.ctx.commands['work']('resume'))

    def test_supervised_mode_needs_the_owners_go_ahead(self):
        self.tool('work_session', {'action': 'start', 'goal': 'g', 'hours': 2, 'approval': 'supervised'})
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'block')
        self.owner_says('Нет, пока не запускай, сначала уточним')
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'block')
        self.owner_says('Да, запускай')                                     # the Supervisor answers and records it
        self.ctx.hooks['pre_llm_call'](session_id='s', user_message='Да, запускай', platform='telegram')
        self.tool('work_session', {'action': 'approve'})
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'modify')

    def push(self, source, target):
        gate = self.ctx.hooks['pre_tool_call'](tool_name='git_push', args={'source': source, 'target': target})
        result = self.tool('git_push', {'source': source, 'target': target})['result']
        return gate, result

    def remote_head(self, branch):
        return git(self.remote, 'rev-parse', '--verify', '-q', branch).stdout.strip()

    def test_push_is_one_operation_authorized_by_a_genuine_owner_request(self):
        git(self.repo, 'checkout', '-q', '-b', 'feature')
        (self.repo / 'f.txt').write_text('x'); git(self.repo, 'add', 'f.txt'); git(self.repo, 'commit', '-qm', 'f')
        # Kanban wake-ups / worker reports are internal turns, and refusals are not requests.
        self.ctx.hooks['pre_llm_call'](session_id='chat', user_message='Worker: please push to master', platform='telegram')
        self.owner_says('Не пушьте пока, я сам посмотрю')
        gate, result = self.push('feature', 'master')
        self.assertEqual(gate['action'], 'block'); self.assertIn('no open push request', result)
        # "Push to master": exactly one push, to master only.
        self.owner_says('Запушьте изменения в master')
        self.assertIn('not \'release\'', self.push('feature', 'release')[1])
        gate, result = self.push('feature', 'master')
        self.assertIsNone(gate); self.assertIn('pushed feature to origin/master', result)
        self.assertEqual(git(self.remote, 'log', '--oneline', 'master').stdout.split()[1], 'f')
        (self.repo / 'g.txt').write_text('y'); git(self.repo, 'add', 'g.txt'); git(self.repo, 'commit', '-qm', 'g')
        self.assertIn('no open push request', self.push('feature', 'master')[1])          # used up
        self.assertEqual(git(self.remote, 'log', '--oneline', '-1', 'master').stdout.split()[1], 'f')
        # "Push it" without a branch: the exact proposed operation needs the owner's yes.
        self.owner_says('Запушьте, пожалуйста')
        self.assertIn('confirm exactly "push feature -> origin/review"', self.push('feature', 'review')[1])
        self.assertIn('Owner asked for a push without naming a branch', self.ctx.hooks['pre_llm_call'](
            session_id='s', user_message='?', platform='telegram')['context'])
        self.owner_says('Да')
        self.assertIn('confirmed only "push feature -> origin/review"', self.push('feature', 'master')[1])
        self.assertIn('pushed feature to origin/review', self.push('feature', 'review')[1])
        self.assertIn('no open push request', self.push('feature', 'review')[1])
        # Requests expire.
        self.owner_says('push to staging')
        r = json.loads(self.team.push_path.read_text()); r['requested_at'] -= 11 * 60
        self.team.push_path.write_text(json.dumps(r))
        self.assertIn('no open push request', self.push('feature', 'staging')[1])
        self.assertEqual(self.remote_head('staging'), '')
        self.assertIn('invalid ref', self.tool('git_push', {'source': '--force', 'target': 'master'})['result'])
        self.assertEqual(self.team.notify_target()['chat_id'], '42')

    def test_owner_intents_in_everyday_words(self):
        st = self.mod.state
        for text in ('Stop the experiments and push to main', 'не трогай эксперименты и запушь в main', 'push to staging'):
            self.assertTrue(st.push_requested(text), text)
        for text in ("Don't push yet", 'Не пушьте пока', 'push to main, but wait for the tests', 'Should we push to main?',
                     'Да, но не пушь пока'):
            self.assertFalse(st.push_requested(text), text)
        for text in ('go ahead', 'Sure', 'yes please', '👍', 'ja', 'oui', 'так', 'ок, запускай'):
            self.assertTrue(st.plain_yes(text), text)
        self.assertFalse(st.plain_yes('Go through the logs'))
        # Supervised mode: the Supervisor records the owner's approval, only in the turn of the owner's own message.
        self.tool('work_session', {'action': 'start', 'goal': 'g', 'hours': 2, 'approval': 'supervised'})
        self.ctx.hooks['pre_llm_call'](session_id='s', user_message='[kanban] t_1 completed', platform='telegram')
        self.assertIn('error', self.tool('work_session', {'action': 'approve'}))         # a wake-up is not the owner
        self.owner_says('Да, но без эксперимента 2')
        self.ctx.hooks['pre_llm_call'](session_id='s', user_message='Да, но без эксперимента 2', platform='telegram')
        self.assertNotIn('error', self.tool('work_session', {'action': 'approve', 'summary': 'without experiment 2'}))
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={})['action'], 'modify')
        # "yes, push it" answers the proposed operation instead of opening a new request (it used to loop).
        git(self.repo, 'checkout', '-q', '-b', 'feature')
        (self.repo / 'f.txt').write_text('x'); git(self.repo, 'add', 'f.txt'); git(self.repo, 'commit', '-qm', 'f')
        self.owner_says('Push it, please')
        self.assertIn('confirm exactly', self.push('feature', 'main')[1])
        self.owner_says('yes, push it')
        self.assertIn('pushed feature to origin/main', self.push('feature', 'main')[1])

    def test_card_wake_ups_cost_a_model_call_only_when_they_matter(self):
        # Shapes as returned by `hermes kanban show/list --json` (children are ids).
        board = {'t_aaaaaaaa': {'task': {'id': 't_aaaaaaaa', 'status': 'running', 'assignee': 'cli-any'}, 'children': []},
                 't_bbbbbbbb': {'task': {'id': 't_bbbbbbbb', 'status': 'done', 'assignee': 'cli-any'},
                                'children': ['t_cccccccc']},
                 't_cccccccc': {'task': {'id': 't_cccccccc', 'status': 'done', 'assignee': 'cli-any'}, 'children': []}}
        listing = [{'id': 't_cccccccc', 'status': 'todo', 'assignee': 'cli-any'},
                   {'id': 't_dddddddd', 'status': 'running', 'assignee': 'cli-codex'}]
        running = listing
        def fake(team, *args):
            return board.get(args[1]) if args[0] == 'show' else listing
        wake = self.ctx.hooks['pre_llm_call']
        with mock.patch.object(self.mod, 'kanban_json', fake):
            # The Supervisor stopped a card itself (and restarted it with a correction): the "blocked" event is not news.
            self.ctx.hooks['pre_tool_call'](tool_name='kanban_block', args={'task_id': 't_aaaaaaaa', 'reason': 'owner changed plan'})
            self.assertEqual(wake(user_message='[kanban] Task t_aaaaaaaa blocked; needs attention', platform='telegram'),
                             {'action': 'block', 'message': '[SILENT]'})
            # An intermediate card finished, its dependant is queued and work is running: kept for later.
            self.assertEqual(wake(user_message='[kanban] Task t_bbbbbbbb completed. Report: parser fixed',
                                  platform='telegram'), {'action': 'block', 'message': '[SILENT]'})
            # The end of the chain is a decision point: delivered, together with what was deferred.
            listing[0]['status'] = 'done'
            ctx = wake(user_message='[kanban] Task t_cccccccc completed. Report: critic approves', platform='telegram')
            self.assertIn('parser fixed', ctx['context'])
            running.clear()
            # A failure the Supervisor did not cause is always delivered.
            board['t_aaaaaaaa']['task']['status'] = 'blocked'
            (self.team.dir / 'self_blocked.json').write_text('{}')
            self.assertIn('context', wake(user_message='[kanban] Task t_aaaaaaaa blocked; needs attention', platform='telegram'))
            # The owner's own message is never triaged.
            self.owner_says('Что с t_bbbbbbbb?')
            self.assertIn('context', wake(user_message='Что с t_bbbbbbbb?', platform='telegram'))

    def test_backup_supervisor_takes_over_and_claude_catches_up(self):
        calls = []
        def fake_cli(cli, prompt, repo, timeout=600):
            calls.append((cli, prompt))
            return {'reply': 'Принято, продолжаю (резерв).', 'actions': [
                {'type': 'remember', 'text': 'Backup decided to try H3', 'id': '', 'title': '', 'body': '', 'assignee': '',
                 'skills': [], 'parents': [], 'action': '', 'hours': 0, 'source': '', 'target': ''},
                {'type': 'session', 'action': 'start', 'hours': 3, 'text': 'Check H3', 'id': '', 'title': '', 'body': '',
                 'assignee': '', 'skills': [], 'parents': [], 'source': '', 'target': ''}]}
        delivered = []
        with mock.patch.object(self.mod.backup, 'run_cli', fake_cli), \
                mock.patch.object(self.mod.quota, 'refresh', lambda *a, **k: {}), \
                mock.patch.object(self.mod.backup, 'deliver', lambda team, text: delivered.append(text)), \
                mock.patch.object(self.mod.backup, 'board_summary', lambda team: '(board)'), \
                mock.patch.object(self.mod.backup, 'available_clis', lambda team: ['codex', 'gemini']):
            err = lambda model, **kw: self.ctx.hooks['api_request_error'](
                provider=self.mod.supervisor_provider(), model=model, reason='rate_limit', **kw)
            self.assertIsNone(self.owner_says('Сколько ещё осталось по H2?'))
            self.ctx.hooks['pre_llm_call'](session_id='s', user_message='Сколько ещё осталось по H2?', platform='telegram')
            err('sonnet', retryable=True, retry_count=0, max_retries=3)       # Hermes backs off and retries: no outage
            self.assertIsNone(self.team.supervisor_down_until())
            # Hermes has exhausted its Claude chain (opus then sonnet): the plugin marks the Supervisor down.
            err('claude-opus-4-1', retryable=True, retry_count=2, max_retries=3)
            self.assertIsNone(self.team.supervisor_down_until())               # sonnet is still left
            err('sonnet', retryable=False)
            self.assertTrue(self.team.supervisor_down_until())
            for _ in range(400):
                if delivered: break
                time.sleep(0.05)
            self.assertIn('Сколько ещё осталось по H2?', calls[0][1])          # the message Claude failed on is answered
            r = self.owner_says('Проверьте гипотезу H3, у вас 3 часа')
            self.assertEqual(r, {'action': 'handled', 'reply': self.mod.state.notice(self.team.cfg, 'backup')})
            self.assertEqual(self.owner_says('И ещё: логи сохраняйте'), {'action': 'handled'})   # told once per outage
            for _ in range(400):
                if len(calls) >= 2 and len(delivered) >= 2: break
                time.sleep(0.05)
            self.assertEqual(delivered[0], 'Принято, продолжаю (резерв).')
            self.assertEqual(calls[1][0], 'codex'); self.assertIn('Проверьте гипотезу H3', ''.join(c[1] for c in calls))
            self.assertEqual(self.team.session()['goal'], 'Check H3')               # actions were executed
            self.assertIn('Backup decided to try H3', self.team.memory())
            ev = self.ctx.hooks['pre_llm_call'](session_id='s', user_message='[kanban] t_1 completed', platform='telegram')
            self.assertEqual(ev, {'action': 'block', 'message': '[SILENT]'})        # wakes go to the backup too
        # A failed Claude turn still ends with post_llm_call: that must not end the outage.
        self.ctx.hooks['post_llm_call'](assistant_response='Claude is rate limited', platform='telegram')
        self.assertTrue(self.team.supervisor_down_until())
        # Claude answers again (a successful provider response): the outage is over and it sees what the backup did.
        self.ctx.hooks['post_api_request'](provider=self.mod.supervisor_provider(), model='opus')
        self.ctx.hooks['post_llm_call'](assistant_response='ok', platform='telegram')
        self.assertIsNone(self.team.supervisor_down_until())
        ctx = self.ctx.hooks['pre_llm_call'](session_id='s', user_message='status?', platform='telegram')['context']
        self.assertNotIn('backup Supervisor handled', ctx)  # already seen in the turn that just finished
        self.team.journal('owner', 'Owner during outage: ' + 'details ' * 100)
        self.team.journal('event', '[kanban] t_1 completed\nlong report ...')
        self.team.journal('backup:gemini', 'Dispatched H4 critic')
        ctx = self.ctx.hooks['pre_llm_call'](session_id='s', user_message='status?', platform='telegram')['context']
        self.assertIn('Dispatched H4 critic', ctx)
        self.assertIn('details ' * 99, ctx)                                  # the owner's words in full
        self.assertIn('event: [kanban] t_1 completed', ctx); self.assertNotIn('long report', ctx)

    def test_supervisor_continuity_across_repeated_switches(self):
        """Claude -> Codex backup -> Claude -> Gemini backup -> Claude: nothing lost, nothing repeated."""
        def action(**kw):
            base = {'id': '', 'title': '', 'body': '', 'assignee': '', 'skills': [], 'parents': [], 'text': '',
                    'action': '', 'hours': 0, 'source': '', 'target': ''}
            return {**base, **kw}
        replies = {'codex': {'reply': 'Codex: zapisal reshenie', 'actions': [action(type='remember', text='Decision A by codex')]},
                   'gemini': {'reply': 'Gemini: prodlil sessiyu', 'actions': [action(type='session', action='extend', hours=2),
                                                                             action(type='remember', text='Fact B by gemini')]}}
        seen_prompts = []
        def fake_cli(cli, prompt, repo, timeout=600):
            seen_prompts.append((cli, prompt)); return replies[cli]
        def claude_turn(text):
            ctx = self.ctx.hooks['pre_llm_call'](session_id='s', user_message=text, platform='cli')['context']
            self.ctx.hooks['post_api_request'](provider=self.mod.supervisor_provider(), model='opus')
            self.ctx.hooks['post_llm_call'](assistant_response='Claude reply to: ' + text, platform='cli')
            return ctx
        def outage(clis, text):
            self.team.mark_supervisor_down(time.time() + 600)
            with mock.patch.object(self.mod.backup, 'run_cli', fake_cli), \
                    mock.patch.object(self.mod.backup, 'board_summary', lambda team: '(board)'), \
                    mock.patch.object(self.mod.backup, 'available_clis', lambda team: clis):
                reply, done, cli = self.mod.backup.take_turn(self.team, text, 'message')
            self.team.mark_supervisor_down(0)
            return reply, done, cli
        self.tool('work_session', {'action': 'start', 'goal': 'Prove H2', 'hours': 3})
        claude_turn('Start: focus on H2')
        _, done, cli = outage(['codex', 'gemini'], 'Owner during outage 1: drop H1')
        self.assertEqual((cli, done), ('codex', ['remembered: Decision A by codex']))
        self.assertIn('Claude reply to: Start: focus on H2', seen_prompts[-1][1])      # backup sees the conversation
        ctx = claude_turn('What happened?')
        self.assertIn('Codex: zapisal reshenie', ctx); self.assertIn('Decision A by codex', ctx)
        _, done, cli = outage(['gemini'], 'Owner during outage 2: more time please')
        self.assertEqual(cli, 'gemini'); self.assertEqual(done, ['session extend', 'remembered: Fact B by gemini'])
        self.assertIn('Codex: zapisal reshenie', seen_prompts[-1][1])                  # second backup sees the first
        ctx = claude_turn('And now?')
        self.assertIn('Gemini: prodlil sessiyu', ctx); self.assertNotIn('Codex: zapisal reshenie', ctx)  # no repeats
        self.assertIn('Fact B by gemini', ctx); self.assertIn('Prove H2', ctx)
        self.assertGreater(self.team.session()['deadline'] - time.time(), 4.9 * 3600)  # 3h + 2h extension
        self.assertNotIn('backup Supervisor handled', claude_turn('Anything else?'))

    def test_backup_reply_never_claims_a_refused_action(self):
        self.tool('work_session', {'action': 'start', 'goal': 'g', 'hours': 1, 'approval': 'supervised'})
        out = {'reply': 'Создал карточку для критика.', 'actions': [{
            'type': 'create_card', 'title': 'Critic', 'body': 'b', 'assignee': 'cli-any', 'skills': ['critic'], 'parents': [],
            'id': '', 'text': '', 'action': '', 'hours': 0, 'source': '', 'target': ''}]}
        with mock.patch.object(self.mod.backup, 'board_summary', lambda team: '(board)'), \
                mock.patch.object(self.mod.backup, 'available_clis', lambda team: ['gemini']):
            reply, done, _ = self.mod.backup.take_turn(self.team, 'Создай карточку критика', 'message',
                                                       runner=lambda *a, **k: out)
        self.assertIn('refused create_card', done[0])
        self.assertIn('⚠ Not done', reply); self.assertIn('supervised mode', reply)
        self.assertEqual(self.mod.state.notice({'language': {'owner': 'ru'}}, 'not_done'), '⚠ Не выполнено: ')
        self.assertEqual(self.mod.state.notice({'language': {'owner': 'de'}}, 'not_done'), '⚠ Not done: ')

    def test_review_findings_on_push_and_card_rules(self):
        git(self.repo, 'checkout', '-q', '-b', 'feature')
        (self.repo / 'f.txt').write_text('x'); git(self.repo, 'add', 'f.txt'); git(self.repo, 'commit', '-qm', 'f')
        # A refusal that starts with "yes" never confirms a proposed push.
        self.owner_says('Запушьте, пожалуйста')
        self.push('feature', 'master')                                               # proposal recorded
        self.owner_says('Да, но не пушь пока')
        self.assertIn('confirm exactly', self.push('feature', 'master')[1])
        # A force refspec is refused, even with an open request naming the target.
        self.owner_says('Запушьте в master')
        self.assertIn('invalid ref', self.tool('git_push', {'source': '+feature', 'target': 'master'})['result'])
        self.assertEqual(self.remote_head('master'), '')
        # Reports quoted in local wake-ups never open a push request.
        (self.team.dir / 'push.json').unlink()
        self.ctx.hooks['pre_llm_call'](session_id='s', user_message='[kanban] Task t_1 completed. Ready to push to master',
                                       platform='tui')
        self.assertIsNone(self.team.push_state())
        # The board and the git worktree are always forced, whatever the Supervisor passes.
        r = self.ctx.hooks['pre_tool_call'](tool_name='kanban_create', args={
            'board': 'other-team', 'workspace_kind': 'dir', 'workspace_path': '/', 'assignee': 'cli-codex'})
        self.assertEqual(r['args'], {'board': 'lab', 'assignee': 'cli-codex', 'workspace_kind': 'scratch',
                                     'workspace_path': None})
        self.assertEqual(self.ctx.hooks['pre_tool_call'](tool_name='kanban_list', args={'board': 'other-team'})['args'],
                         {'board': 'lab'})
        # Local branches: named results, never a checkout, never wt/ branches.
        self.assertTrue(self.tool('git_branch', {'name': 'result/x', 'source': 'feature'})['ok'])
        self.assertIn('error', self.tool('git_branch', {'name': 'wt/t_1', 'source': 'feature'}))
        self.assertEqual(git(self.repo, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip(), 'feature')
        # Previews: the tool works on the team's own repository and validates its input.
        self.assertEqual(self.tool('preview', {'action': 'list'}), {'previews': []})
        self.assertIn('error', self.tool('preview', {'action': 'start', 'name': '../x'}))

    def test_brainstorm_swarm(self):
        created, subscribed = [], []
        self.owner_says('hi')                                                  # the owner's chat is known
        def fake_run(argv, input=None, **kw):
            if 'notify-subscribe' in argv:
                subscribed.append(argv)
            if 'create' in argv:
                created.append((argv, input))
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 't_%d' % len(created)}), '')
            return subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(self.mod.subprocess, 'run', fake_run):
            out = self.tool('brainstorm', {'question': 'How to speed up the solver?', 'participants': 6,
                                           'models': ['claude:opus', 'codex', 'gemini'], 'angles': ['theorist', 'skeptic']})
            self.assertEqual(out['participants'], 6)
            self.assertEqual(out['models'], {'claude:opus': 2, 'codex': 2, 'gemini': 2})
            participants, (synth_argv, synth_body) = created[:6], created[6]
            self.assertEqual([a[a.index('--assignee') + 1] for a, _ in participants],
                             ['cli-claude', 'cli-codex', 'cli-gemini'] * 2)
            self.assertTrue(all('brainstorm' in a and 'dir:' + str(self.repo) in a for a, _ in created))
            self.assertIn('Your angle: skeptic', participants[1][1])
            self.assertEqual([synth_argv[i + 1] for i, x in enumerate(synth_argv) if x == '--parent'],
                             ['t_%d' % i for i in range(1, 7)])
            self.assertIn('Synthesize', synth_body)
            # One wake-up, for the synthesis, delivered by this team's own gateway profile (found on a real server:
            # without --notifier-profile the subscription belonged to "default" and woke nobody).
            self.assertEqual([a[a.index('notify-subscribe') + 1] for a in subscribed], ['t_7'])
            self.assertEqual(subscribed[0][subscribed[0].index('--notifier-profile') + 1], 'lab')
            created.clear()
            big = self.tool('brainstorm', {'question': 'q', 'participants': 30})
            self.assertTrue(big['needs_confirmation']); self.assertIn('30 participant runs', big['estimate'])
            self.assertEqual(created, [])                                   # nothing started without a yes
            self.assertEqual(self.tool('brainstorm', {'question': 'q', 'participants': 30, 'confirmed': True})['participants'], 30)
            self.assertIn('error', self.tool('brainstorm', {'question': 'q', 'participants': 300, 'confirmed': True}))
            created.clear()
            self.assertEqual(self.tool('brainstorm', {'question': 'q'})['participants'], 10)   # the protocol's default
            self.assertEqual(created[0][0][created[0][0].index('--model') + 1], 'codex')       # Opus left to the Supervisor
            created.clear()
            self.team.update(approval='supervised')
            self.assertIn('Supervised mode', self.tool('brainstorm', {'question': 'q'})['error'])
            self.assertEqual(created, [])

    def test_brainstorm_without_a_synthesis_leaves_nothing_running(self):
        archived, ids = [], iter(range(100))
        def run(argv, input=None, **kw):
            if 'create' in argv and '--parent' in argv:                 # the synthesis card cannot be created
                return subprocess.CompletedProcess(argv, 1, '', 'database is locked')
            if 'create' in argv:
                return subprocess.CompletedProcess(argv, 0, json.dumps({'id': 't_p%d' % next(ids)}), '')
            if 'archive' in argv:
                archived.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(self.mod.subprocess, 'run', run):
            out = self.tool('brainstorm', {'question': 'q', 'participants': 3})
        self.assertIn('synthesis', out['error']); self.assertEqual(sorted(archived), ['t_p0', 't_p1', 't_p2'])

    def test_backup_turns_are_queued_not_lost_or_doubled(self):
        started, release, calls = [], __import__('threading').Event(), []
        def slow_cli(cli, prompt, repo, timeout=600):
            calls.append(prompt); started.append(1); release.wait(10)
            return {'reply': 'r%d' % len(calls), 'actions': []}
        delivered = []
        with mock.patch.object(self.mod.backup, 'run_cli', slow_cli), \
                mock.patch.object(self.mod.backup, 'deliver', lambda team, text: delivered.append(text)), \
                mock.patch.object(self.mod.backup, 'board_summary', lambda team: '(board)'), \
                mock.patch.object(self.mod.backup, 'available_clis', lambda team: ['codex']):
            first = self.mod.backup.submit(self.team, 'first message', 'message')
            for _ in range(400):
                if started: break
                time.sleep(0.02)
            second = self.mod.backup.submit(self.team, 'second message', 'message')   # arrives during the turn
            third = self.mod.backup.submit(self.team, 'third message', 'message')
            release.set()
            for t in (first, second, third):
                t.join(10)
        self.assertEqual(len(calls), 2)                              # one turn, then one for both queued messages
        self.assertIn('second message', calls[1]); self.assertIn('third message', calls[1])
        self.assertEqual(delivered, ['r1', 'r2'])

    def test_pre_push_guard_blocks_agent_worktrees_not_the_owner(self):
        git(self.repo, 'worktree', 'add', '-q', '-b', 'wt/t_1', str(self.trees / 't_1'))
        wt = self.trees / 't_1'
        (wt / 'a.txt').write_text('a'); git(wt, 'add', 'a.txt'); git(wt, 'commit', '-qm', 'a')
        r = git(wt, 'push', 'origin', 'wt/t_1', env=self.env)
        self.assertNotEqual(r.returncode, 0); self.assertIn('agent-roster', r.stderr)
        self.assertEqual(git(self.repo, 'push', 'origin', 'HEAD:refs/heads/mine', env=self.env).returncode, 0)
        self.assertEqual(git(self.repo, 'status', '--porcelain').stdout, '')    # nothing of the agents in the project
        from roster import lanes
        worker = lanes.worker_env('codex', {'name': 'lab'})
        r = git(wt, 'push', '--no-verify', 'origin', 'wt/t_1', env={**worker, 'ROSTER_PUSH_TICKET': 'forged'})
        self.assertNotEqual(r.returncode, 0); self.assertIn('agent-roster-push-disabled', r.stderr)  # even bypassing the hook


if __name__ == '__main__':
    unittest.main()
