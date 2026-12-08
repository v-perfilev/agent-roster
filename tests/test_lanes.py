"""Lane runner against the REAL `hermes kanban` CLI (temporary HERMES_HOME) and fake agent CLIs.

No model is called: codex/claude/agy are tests/fake_agent_cli.py with the real CLIs' output formats.
Each test reproduces a failure class found in the review of the previous design.
"""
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
from roster import lanes, quota  # noqa: E402
from support import slow  # noqa: E402

HERMES = shutil.which('hermes')


@slow
@unittest.skipUnless(HERMES, 'hermes CLI not installed')
class LaneRunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(); root = Path(cls.tmp.name)
        # A new Hermes home sets up its own Python environment first (~10 s): the parallel full suite prepares one
        # and every worker uses it (each test still has its own board).
        shared = os.environ.get('AGENT_ROSTER_TEST_HERMES_HOME')
        cls.hermes_home = Path(shared) if shared else root / 'hermes'
        if not shared:
            cls.hermes_home.mkdir()
            (cls.hermes_home / 'config.yaml').write_text('auth:\n  adopt_external_logins: false\n')
        cls.home = root / 'roster'; cls.bin = root / 'bin'; cls.bin.mkdir()
        for name in ('codex', 'claude', 'agy'):
            (cls.bin / name).symlink_to(ROOT / 'tests' / 'fake_agent_cli.py')
        cls.env = mock.patch.dict(os.environ, {'PATH': str(cls.bin) + os.pathsep + os.environ['PATH'],
                                               'HERMES_HOME': str(cls.hermes_home)})
        cls.env.start()
        cls.homes = [mock.patch.object(lanes, 'HOME', cls.home), mock.patch.object(quota, 'HOME', cls.home),
                     mock.patch.object(quota, 'SNAPSHOT', cls.home / 'quota.json')]
        for p in cls.homes:
            p.start()
        if not shared:
            subprocess.run([HERMES, 'kanban', 'boards', 'create', 'warmup'], capture_output=True, timeout=120)
        cls.counter = 0

    @classmethod
    def tearDownClass(cls):
        for p in cls.homes:
            p.stop()
        cls.env.stop(); shutil.rmtree(cls.tmp.name, ignore_errors=True)

    def setUp(self):
        type(self).counter += 1
        self.board = 'b%d-%d-%s' % (os.getpid() % 10000, self.counter, os.urandom(3).hex())   # unique per run
        self.dir = Path(tempfile.mkdtemp(dir=self.tmp.name)); self.repo = self.dir / 'repo'; self.repo.mkdir()
        for args in (['init', '-q'], ['commit', '-q', '--allow-empty', '-m', 'init']):
            subprocess.run(['git', '-c', 'user.name=o', '-c', 'user.email=o@l', *args], cwd=self.repo, check=True)
        self.plan = self.dir / 'plan.json'; self.log = self.dir / 'log.txt'
        os.environ.update(FAKE_PLAN=str(self.plan), FAKE_LOG=str(self.log))
        shutil.rmtree(self.home, ignore_errors=True)
        self.team = {'name': self.board, 'board': self.board, 'repo': str(self.repo), 'team_dir': str(self.dir),
                     'order': ['codex', 'claude', 'gemini'], 'max_runtime_minutes': 5, 'attempts': 2,
                     'idle_wake_minutes': 0.01, 'report_every_minutes': 600}
        self.register()
        self.hermes = lanes.Hermes(HERMES, self.hermes_home)
        subprocess.run([HERMES, 'kanban', 'boards', 'create', self.board], capture_output=True, check=True, timeout=60)
        self.runners = []
        self.addCleanup(self.stop_runners)

    def wt(self, cid):
        return self.dir / 'worktrees' / cid               # the team folder's worktrees, never inside the project

    def register(self, **changes):
        self.team.update(changes)
        (self.home / 'teams').mkdir(parents=True, exist_ok=True)
        (self.home / 'teams' / (self.board + '.json')).write_text(json.dumps(self.team))

    def stop_runners(self):
        for r in self.runners:
            r.stopping.set()
        subprocess.run(['pkill', '-f', 'fake_agent_cli.py.*' + self.dir.name], capture_output=True)
        end = time.monotonic() + 15                     # no runner thread may outlive its test
        while time.monotonic() < end and any(r.jobs for r in self.runners):
            time.sleep(0.2)

    def set_plan(self, **plan):
        self.plan.write_text(json.dumps(plan))

    def runner(self, limits=None, clock=time.time):
        limits = limits or {'codex': 2, 'claude': 2, 'gemini': 2}
        cfg = {**lanes.DEFAULTS, 'agents': {k: {'limit': v} for k, v in limits.items()}, 'poll_seconds': 0.2,
               'quota_refresh_minutes': 1e9, 'hermes': HERMES, 'hermes_home': str(self.hermes_home)}
        r = lanes.Runner(config=cfg, clock=clock); self.runners.append(r); return r

    def create(self, title, assignee='cli-any', parents=(), body='task', skills=()):
        args = ['create', title, '--body', body, '--assignee', assignee, '--workspace', 'scratch', '--json']   # as the plugin
        for p in parents:
            args += ['--parent', p]
        for s in skills:
            args += ['--skill', s]
        return json.loads(self.hermes.kanban(self.board, *args))['id']

    def card(self, cid):
        return self.hermes.show(self.board, cid)

    def drive(self, runner, done, timeout=90):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            runner.tick()
            if done():
                return
            time.sleep(0.3)
        self.fail('condition not reached; board: %s' % [(c['id'], c['status']) for c in self.hermes.tasks(self.board)])

    def status(self, cid):
        return self.card(cid)['task']['status']

    def runs(self):
        return [l.split() for l in self.log.read_text().splitlines()] if self.log.exists() else []

    # ------------------------------------------------------------------ tests
    def test_full_agent_runs_in_hermes_worktree_and_reports(self):
        self.set_plan(codex=['ok'])
        cid = self.create('Implement feature', 'cli-codex')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        detail = self.card(cid)
        summary = detail.get('latest_summary') or json.dumps(detail)
        self.assertIn('Done by codex', summary)
        self.assertIn('wt/' + cid, summary)
        meta = json.dumps(detail)
        self.assertIn('"output_tokens": 300', meta)                         # who spent what, per card
        cli, _, _, _, cwd = self.runs()[0]
        self.assertEqual(os.path.realpath(cwd), os.path.realpath(self.wt(cid)))  # in its worktree, in the team folder
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), ['.git'])   # the project folder: only the project
        log = subprocess.run(['git', 'log', '--oneline', 'wt/' + cid], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertIn('fake work codex', log)                              # its commit is on the card branch
        self.assertEqual(subprocess.run(['git', 'status', '--porcelain'], cwd=self.repo, capture_output=True,
                                        text=True).stdout, '')               # the owner's checkout is untouched

    def test_a_host_with_two_subscriptions_never_uses_the_third(self):
        # The host has only two agent CLIs (config.json "agents"); a card that prefers the third still runs.
        self.set_plan(codex=['ok'])
        cid = self.create('Prefers a CLI this host does not have', 'cli-gemini')
        r = self.runner(limits={'codex': 2, 'claude': 2})
        self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual([x[0] for x in self.runs()], ['codex'])
        with mock.patch.object(quota, 'HOME', self.home):
            (self.home / 'config.json').write_text(json.dumps({'agents': ['claude', 'codex']}))
            from roster import agents, install
            self.assertEqual(agents.names(), ['claude', 'codex'])
            self.assertEqual(lanes.load_teams()[0]['order'], ['codex', 'claude', 'gemini'])   # the team's own setting
            reg = {k: v for k, v in self.team.items() if k != 'order'}
            (self.home / 'teams' / (self.board + '.json')).write_text(json.dumps(reg))
            self.assertEqual(lanes.load_teams()[0]['order'], ['claude', 'codex'])            # default: the host's
            (self.dir / 'team.json').write_text(json.dumps({'name': 'x', 'project': str(self.repo),
                                                            'supervisor': {'model': 'opus'}}))
            dist = self.dir / 'dist'
            install.render_distribution(self.dir, json.loads((self.dir / 'team.json').read_text()), self.repo, dist)
            soul = (dist / 'SOUL.md').read_text()
            self.assertIn('`cli-codex`', soul); self.assertNotIn('gemini', soul.lower()); self.assertNotIn('agy', soul)

    def test_brainstorm_participants_think_read_only_and_feed_the_synthesis(self):
        def think(title, model, parents=(), body='Question: how to speed up the solver?'):
            args = ['create', title, '--body', body, '--assignee', 'cli-any', '--model', model, '--skill', 'brainstorm',
                    '--workspace', 'dir:%s' % self.repo, '--json']
            for p in parents:
                args += ['--parent', p]
            return json.loads(self.hermes.kanban(self.board, *args))['id']
        self.set_plan(claude=['ok', 'quota'], codex=['ok'], gemini=['ok'])   # one participant hits a usage limit
        ids = [think('P1', 'claude:sonnet'), think('P2', 'codex'), think('P3', 'gemini'), think('P4', 'claude:opus')]
        synth = think('Synthesis', 'claude:opus', ids, 'Synthesize the answers above.')
        r = self.runner(); self.drive(r, lambda: self.status(synth) == 'done', timeout=120)
        answers = {cid: self.card(cid).get('latest_summary') or '' for cid in ids}
        self.assertIn('Idea from claude:sonnet', answers[ids[0]])                  # per-card model honoured
        self.assertIn('Idea from codex', answers[ids[1]]); self.assertIn('Idea from gemini', answers[ids[2]])
        self.assertTrue(answers[ids[3]])                                          # quota: another CLI answered
        self.assertIn('SYNTHESIS', self.card(synth).get('latest_summary') or '')
        args = [json.loads(l) for l in Path(str(self.log) + '.args').read_text().splitlines()]
        # Participants answer independently: Hermes' "recent work" of the shared assignee is not in their prompts.
        self.assertFalse([a for a in args if 'Synthesize' not in a['prompt'] and 'Idea from' in a['prompt']])
        self.assertIn('Idea from codex', [a for a in args if 'Synthesize' in a['prompt']][-1]['prompt'])
        def read_only(a):   # claude: plan mode; codex: read-only profile; agy: allowed to read the project only
            if a['cli'] == 'gemini':
                allow = json.loads(a['argv'][a['argv'].index('--settings') + 1])['permissions']['allow']
                return '--mode' not in a['argv'] and not [r for r in allow if r.startswith(('write_file', 'command'))]
            return 'plan' in a['argv'] or any('read-only' in x for x in a['argv'])
        self.assertTrue(all(read_only(a) for a in args))
        self.assertTrue(all(os.path.realpath(c[4]) == os.path.realpath(self.repo) for c in self.runs()))  # no worktree
        self.assertFalse((self.dir / 'worktrees').exists() and any((self.dir / 'worktrees').iterdir()))
        self.assertEqual(subprocess.run(['git', 'status', '--porcelain'], cwd=self.repo, capture_output=True,
                                        text=True).stdout, '')

    def test_nothing_new_starts_while_the_service_stops(self):
        r = self.runner(); r.stopping.set()
        self.assertEqual(r.attempt(self.team, 't_x', 'codex', str(self.repo), 'p', self.dir), ('detached', '', ''))
        cid = self.create('Later'); r.tick(); time.sleep(0.5)
        self.assertEqual((self.status(cid), self.runs()), ('ready', []))

    def test_per_card_model_on_ordinary_cards(self):
        self.assertEqual(lanes.card_model({'model_override': 'claude:sonnet'}), ('claude', 'sonnet'))
        self.assertEqual(lanes.card_model({'model_override': 'sonnet'}), ('claude', 'sonnet'))
        self.assertEqual(lanes.card_model({'model_override': 'gemini'}), ('gemini', None))
        self.assertEqual(lanes.card_model({'model_override': 'gpt-5-codex'}), ('codex', 'gpt-5-codex'))
        self.assertEqual(lanes.card_model({'model_override': 'nonsense'}), (None, None))
        r = self.runner()
        self.assertEqual(r.order(self.team, {'assignee': 'cli-any', 'model_override': 'gemini'})[0], 'gemini')
        self.assertEqual(r.model_for(self.team, [], 'claude', {'model_override': 'claude:haiku'}), 'haiku')
        self.assertIsNone(r.model_for(self.team, [], 'codex', {'model_override': 'claude:haiku'}))

    def test_child_card_builds_on_parent_branch(self):
        self.set_plan(claude=['ok', 'parent'])
        parent = self.create('Write base', 'cli-claude', body='WRITE-PARENT')
        child = self.create('Extend base', 'cli-claude', parents=[parent])
        r = self.runner(); self.drive(r, lambda: self.status(child) == 'done')
        self.assertTrue((self.wt(child) / 'parent.txt').exists())
        self.assertNotIn('noparent', [x[1] for x in self.runs()])

    def test_usage_limit_falls_back_to_another_cli_instead_of_ending_the_run(self):
        # Review P0-1/P0-2: a usage limit (real Claude/Codex wording) used to end the whole run.
        self.set_plan(codex=['quota'], claude=['ok'])
        cid = self.create('Implement', 'cli-codex')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual([x[:2] for x in self.runs()], [['codex', 'quota'], ['claude', 'ok']])
        self.assertGreater(r.cooldown.get('codex', 0), time.time() + 600)
        self.assertIn('continuing with claude', json.dumps(self.card(cid)))

    def test_exhausted_quota_parks_card_until_a_cli_is_available(self):
        self.set_plan(codex=['quota'], claude=['quota'], gemini=['quota'])
        cid = self.create('Long task')
        r = self.runner(); self.drive(r, lambda: len(self.runs()) == 3 and not r.jobs)
        self.assertEqual(self.status(cid), 'ready')          # waiting, not blocked, no failure counted
        r.tick(); time.sleep(0.5); self.assertEqual(len(self.runs()), 3)  # nothing starts while all cool down
        r.cooldown.clear()                                     # quota reset
        self.drive(r, lambda: self.status(cid) == 'done')

    def test_repeated_failure_blocks_with_evidence_for_the_supervisor(self):
        self.set_plan(codex=['fail'], claude=['fail'])
        cid = self.create('Fragile task')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'blocked')
        self.assertEqual([x[0] for x in self.runs()], ['codex', 'claude'])   # second attempt on another CLI
        self.assertIn('segmentation fault', json.dumps(self.card(cid)))

    def test_runner_error_after_the_agent_finished_completes_without_paying_again(self):
        # Review: an exception while completing the card sent it back to ready and the agent ran (and cost) again.
        self.set_plan(codex=['ok', 'ok', 'ok'])
        cid = self.create('Finished but completing fails once', 'cli-codex')
        r = self.runner(); real = r.finish; calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('hermes kanban complete failed: database is locked')
            return real(*a, **k)
        with mock.patch.object(r, 'finish', side_effect=flaky):
            self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual(len(self.runs()), 1)                          # the CLI ran once
        self.assertIn('Done by codex', json.dumps(self.card(cid)))

    def test_a_card_the_runner_keeps_failing_on_is_blocked_not_retried_forever(self):
        self.set_plan(codex=['ok'] * 5)
        cid = self.create('Runner keeps failing', 'cli-codex')
        r = self.runner()
        with mock.patch.object(r, 'merge_parents', side_effect=RuntimeError('git exploded')):
            self.drive(r, lambda: self.status(cid) == 'blocked')
        self.assertIn('lane runner itself failed on this card 2 times', json.dumps(self.card(cid)))
        self.assertEqual(self.runs(), [])

    def test_a_card_that_keeps_coming_back_is_blocked_after_max_runs(self):
        # Usage-limit bounces used to be free retries: a card could cycle through the CLIs for the whole night.
        self.register(attempts=10, max_runs=3)
        self.set_plan(codex=['fail'] * 5, claude=['fail'] * 5, gemini=['fail'] * 5)
        cid = self.create('Never finishes')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'blocked')
        self.assertEqual(len(self.runs()), 3)
        self.assertIn('Ran 3 times without finishing', json.dumps(self.card(cid)))

    def test_a_prompt_too_long_for_agy_goes_to_another_cli(self):
        # agy takes the prompt as one argument; Linux refuses arguments over 128 KiB (E2BIG).
        (self.dir / 'worker.md').write_text('Conventions. ' * 9000)       # ~117 KB of team context
        self.register(order=['gemini', 'codex'])
        self.set_plan(codex=['ok'])
        cid = self.create('Long context', 'cli-gemini')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual([x[0] for x in self.runs()], ['codex'])
        history = json.loads((self.home / 'runs' / cid / 'attempts.json').read_text())
        self.assertEqual([(h['cli'], h['outcome']) for h in history], [('gemini', 'unsuitable'), ('codex', 'ok')])

    def test_merge_conflicts_are_never_committed_and_the_note_survives_a_retry(self):
        run = lambda *a, cwd=self.repo: subprocess.run(['git', '-c', 'user.name=o', '-c', 'user.email=o@l', *a], cwd=cwd,
                                                     check=True, capture_output=True, text=True).stdout
        (self.repo / 'f.txt').write_text('base\n'); run('add', 'f.txt'); run('commit', '-qm', 'base')
        run('checkout', '-qb', 'wt/p1'); (self.repo / 'f.txt').write_text('parent\n'); run('commit', '-qam', 'p1')
        run('checkout', '-q', '-'); run('worktree', 'add', '-qb', 'wt/c1', str(self.wt('c1')))
        ws = self.wt('c1')
        (ws / 'f.txt').write_text('child\n'); run('commit', '-qam', 'c1', cwd=ws)
        r = self.runner(); base = self.home / 'runs' / 'c1'
        note = r.merge_parents(str(ws), {'parents': ['p1']}, base)
        self.assertIn('wt/p1 produced conflicts', note)
        head = run('rev-parse', 'HEAD', cwd=ws)
        r.commit_leftovers(str(ws), 'title', 'failed attempt')
        self.assertEqual(run('rev-parse', 'HEAD', cwd=ws), head)          # no commit with conflict markers
        self.assertEqual(r.merge_parents(str(ws), {'parents': ['p1']}, base), note)   # next attempt: same note

    def test_independent_work_is_not_held_behind_a_slow_card(self):
        # Review P1: the old wave barrier idled ready work behind unrelated slow tasks.
        self.set_plan(claude=['slow60'], codex=['ok', 'ok'])        # still running when the others are done
        slow = self.create('Slow experiment', 'cli-claude')
        a = self.create('Quick step', 'cli-codex')
        b = self.create('Next step', 'cli-codex', parents=[a])
        r = self.runner(); self.drive(r, lambda: self.status(b) == 'done', timeout=120)
        self.assertEqual(self.status(slow), 'running')

    def test_hung_cli_is_stopped_at_the_card_timeout(self):
        self.register(max_runtime_minutes=0.05, attempts=1)
        self.set_plan(codex=['hang'])
        cid = self.create('Hangs', 'cli-codex')
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'blocked', timeout=60)
        self.assertIn('timed out', json.dumps(self.card(cid)))
        self.assertEqual(subprocess.run(['pgrep', '-f', str(self.wt(cid))], capture_output=True).stdout, b'')

    def test_restart_adopts_live_cli_and_requeues_orphans(self):
        self.set_plan(codex=['slow6', 'hang', 'ok'])
        live = self.create('Survives restart', 'cli-codex')
        r1 = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0})
        self.drive(r1, lambda: bool(self.runs()) or bool(r1.jobs) and (self.home / 'runs' / live / 'current.json').exists())
        r1.stopping.set(); time.sleep(3)                           # service stops; the CLI keeps running
        r2 = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0}); r2.recover()
        self.drive(r2, lambda: self.status(live) == 'done')
        self.assertEqual([x[:2] for x in self.runs()], [['codex', 'ok']])   # adopted, not run twice
        orphan = self.create('Orphaned by a crash', 'cli-codex')
        r2.tick(); self.drive(r2, lambda: (self.home / 'runs' / orphan / 'current.json').exists())
        job = json.loads((self.home / 'runs' / orphan / 'current.json').read_text())
        r2.stopping.set(); time.sleep(2.5); lanes.kill_group(job['pgid'], grace=2)   # host crash: CLI gone too
        r3 = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0}); r3.recover()
        self.assertEqual(self.status(orphan), 'ready')
        self.drive(r3, lambda: self.status(orphan) == 'done')

    def test_pause_stops_running_card_and_keeps_its_work(self):
        self.set_plan(codex=['hang'])
        cid = self.create('Paused work', 'cli-codex')
        r = self.runner(); self.drive(r, lambda: any(x[1] == 'hang' for x in self.runs()))
        ws = self.wt(cid)
        (ws / 'draft.txt').write_text('unsaved progress')
        lanes.update_session(self.team, active=True, paused=True, deadline=time.time() + 3600, started=time.time())
        self.drive(r, lambda: self.status(cid) == 'ready' and not r.jobs)
        log = subprocess.run(['git', 'log', '--stat', '-1', 'wt/' + cid], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertIn('draft.txt', log)
        r.tick(); time.sleep(0.5); self.assertEqual(self.status(cid), 'ready')   # nothing restarts while paused

    def test_watchdog_keeps_session_alive_and_enforces_deadline(self):
        lanes.update_session(self.team, active=True, goal='g', started=time.time() - 120, deadline=time.time() + 3600,
                             last_wake=0, notify={'platform': 'telegram', 'chat_id': '4242', 'chat_type': 'dm'})
        r = self.runner(); r.tick()
        wakes = [c for c in self.hermes.tasks(self.board) if c['assignee'] == 'roster-watchdog']
        self.assertEqual([c['status'] for c in wakes], ['done'])
        subs = self.hermes.kanban(self.board, 'notify-list', wakes[0]['id'])
        self.assertIn('4242', subs); self.assertIn('wake', subs)
        lanes.update_session(self.team, deadline=time.time() - 1)
        r.tick()
        texts = json.dumps(self.hermes.tasks(self.board))
        self.assertIn('deadline reached', texts)
        self.set_plan(codex=['ok'])
        late = self.create('After deadline', 'cli-codex')
        r.tick(); time.sleep(0.5)
        self.assertEqual(self.status(late), 'ready')          # no new work after the deadline
        self.assertTrue(lanes.read_json(lanes.session_path(self.team))['deadline_announced'])

    def test_finishing_the_session_stops_running_cards_and_blocks_queued_ones(self):
        # Review: /work stop and finish left workers running and queued cards starting afterwards.
        from roster import backup, state
        lanes.update_session(self.team, active=True, goal='g', started=time.time(), deadline=time.time() + 3600,
                             last_wake=time.time(), last_report=time.time())
        self.set_plan(codex=['hang'])
        running = self.create('Long run', 'cli-codex')
        queued = self.create('Queued', 'cli-codex')                     # one codex slot: stays ready
        child = self.create('Child', 'cli-codex', parents=[running])
        r = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0})
        self.drive(r, lambda: self.status(running) == 'running' and self.runs())
        backup.session_action(state.Team(self.board), 'finish', None, 'stopped by the owner')
        self.drive(r, lambda: all(self.status(c) == 'blocked' for c in (running, queued)))
        self.assertEqual(self.status(child), 'todo')                   # waits for its stopped parent
        self.assertIn('work session was finished', json.dumps(self.card(running)))
        self.assertIn(running, json.dumps(lanes.read_json(self.home / 'teams' / self.board / 'self_blocked.json')))
        self.set_plan(codex=['ok'])
        later = self.create('Asked after the session', 'cli-codex')   # new work outside a session still runs
        self.drive(r, lambda: self.status(later) == 'done')
        self.assertEqual(self.status(queued), 'blocked')

    def test_deadline_wakes_only_and_the_session_finishes_by_itself(self):
        offset = [0.0]; clock = lambda: time.time() + offset[0]
        lanes.update_session(self.team, active=True, goal='g', started=clock(), deadline=clock() + 60, last_wake=clock(),
                             last_report=clock(), notify={'platform': 'telegram', 'chat_id': '4242', 'chat_type': 'dm'})
        r = self.runner(clock=clock)
        offset[0] += 120; r.tick()
        wake = [c for c in self.hermes.tasks(self.board) if c['assignee'] == 'roster-watchdog'][0]
        subs = self.hermes.kanban(self.board, 'notify-list', wake['id'])
        self.assertIn('wake', subs); self.assertNotIn('notify+wake', subs)   # no English card text in the owner's chat
        left = self.create('Never started')
        offset[0] += 31 * 60; r.tick(); r.tick()
        s = lanes.read_json(lanes.session_path(self.team))
        self.assertFalse(s['active']); self.assertIn('automatically', s['outcome'])
        self.assertEqual(self.status(left), 'blocked')

    def test_a_deliberate_wait_is_not_idleness(self):
        offset = [0.0]; clock = lambda: time.time() + offset[0]
        from roster import backup, state
        lanes.update_session(self.team, active=True, goal='g', started=clock(), deadline=clock() + 9 * 3600,
                             last_wake=clock(), last_report=clock())
        backup.session_action(state.Team(self.board), 'wait', 3, 'GPU training run')
        r = self.runner(clock=clock)
        for _ in range(6):                                  # three hours of an empty board: no reminder, no pause
            offset[0] += 1700; r.tick()
        self.assertFalse(lanes.read_json(lanes.session_path(self.team)).get('paused'))
        self.assertNotIn('no task is queued', json.dumps(self.hermes.tasks(self.board)))
        offset[0] += 1000; r.tick()
        self.assertIn('The wait you asked for is over (GPU training run)', json.dumps(self.hermes.tasks(self.board)))

    def test_long_session_survives_faults_restart_and_deadline_in_accelerated_time(self):
        offset = [0.0]; clock = lambda: time.time() + offset[0]
        self.register(report_every_minutes=30, idle_wake_minutes=600)
        lanes.update_session(self.team, active=True, goal='g', started=clock(), deadline=clock() + 9 * 3600,
                             last_wake=clock(), last_report=clock())
        self.set_plan(codex=['quota', 'slow4', 'ok', 'ok'], claude=['fail', 'slow4', 'ok', 'ok'], gemini=['quota', 'ok', 'ok'])
        a, b, c = (self.create('Part %s' % x) for x in 'abc')
        d = self.create('Combine', parents=[a, b, c]); e = self.create('Polish', parents=[d])
        r1 = self.runner(clock=clock)
        self.drive(r1, lambda: r1.cooldown.get('codex', 0) > clock() and r1.jobs)   # a usage limit was handled
        r1.stopping.set(); time.sleep(2.5)                          # service restart in the middle of the work
        r1.write_status()
        r2 = self.runner(clock=clock); r2.recover()
        self.assertGreater(r2.cooldown.get('codex', 0), clock())    # cooldowns survive the restart
        self.drive(r2, lambda: not r2.jobs and all(self.status(x) in ('ready', 'done') for x in (a, b, c)), timeout=120)
        offset[0] += 3600                                           # one hour later: quotas reset
        r2.cooldown = {k: v for k, v in r2.cooldown.items() if v > clock()}
        self.drive(r2, lambda: self.status(e) == 'done', timeout=180)
        for parent in (a, b, c):                                    # fan-in card built on all three branches
            self.assertEqual(subprocess.run(['git', 'merge-base', '--is-ancestor', 'wt/' + parent, 'wt/' + d],
                                            cwd=self.repo).returncode, 0)
        oks = [x for x in self.runs() if x[1] == 'ok']
        self.assertEqual(len(oks), 5)                               # every card succeeded exactly once
        self.assertIn('progress report', json.dumps(self.hermes.tasks(self.board)))
        offset[0] += 9 * 3600                                       # past the deadline
        late = self.create('Too late'); r2.tick(); time.sleep(0.5)
        self.assertEqual(self.status(late), 'ready')
        self.assertIn('deadline reached', json.dumps(self.hermes.tasks(self.board)))

    def test_when_a_models_own_limit_ends_the_role_goes_on_with_its_next_model(self):
        # Fable has its own weekly limit: when it ends, only Fable pauses and the card goes on with Opus (the whole of
        # Claude used to pause for half an hour, Opus roles included).
        roles = self.dir / 'roles'; roles.mkdir()
        (roles / 'mathematician.md').write_text('---\ndescription: m\nmodels: claude:fable, claude:opus, codex\n'
                                                'effort: high\n---\nDerive.\n')
        now = time.time()
        (self.home).mkdir(parents=True, exist_ok=True)
        (self.home / 'quota.json').write_text(json.dumps({'claude': {'observed_at': now, 'buckets': [
            {'bucket': 'session', 'remaining_percent': 70, 'reset_at': now + 3600},
            {'bucket': 'weekly_scoped:fable', 'remaining_percent': 0, 'reset_at': now + 86400}]}}))
        self.set_plan(claude=['quota', 'ok'])
        cid = self.create('Derive the bound', skills=['mathematician'])
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        calls = [json.loads(l) for l in (self.log.parent / (self.log.name + '.args')).read_text().splitlines()]
        self.assertEqual([(c['cli'], c['argv'][c['argv'].index('--model') + 1]) for c in calls],
                         [('claude', 'fable'), ('claude', 'opus')])
        self.assertTrue(all(c['argv'][c['argv'].index('--effort') + 1] == 'high' for c in calls))
        self.assertGreater(r.cooldown.get('claude:fable', 0), time.time())
        self.assertNotIn('claude', {k: v for k, v in r.cooldown.items() if v > time.time()})   # Opus keeps working
        second = self.create('Another derivation', skills=['mathematician'])
        self.set_plan(claude=['ok'])
        self.drive(r, lambda: self.status(second) == 'done')
        last = json.loads((self.log.parent / (self.log.name + '.args')).read_text().splitlines()[-1])
        self.assertEqual(last['argv'][last['argv'].index('--model') + 1], 'opus')       # Fable skipped while it rests

    def test_role_model_priorities_and_notes_of_a_stateful_role(self):
        roles = self.dir / 'roles'; roles.mkdir()
        (roles / 'critic.md').write_text('---\ndescription: critic\nmodels: gemini, claude:opus\nsession: stateful\n---\nBe harsh.\n')
        self.set_plan(gemini=['quota'], claude=['ok', 'ok'])
        first = self.create('Review A', skills=['critic'])
        r = self.runner(); self.drive(r, lambda: self.status(first) == 'done')
        calls = [json.loads(l) for l in (self.log.parent / (self.log.name + '.args')).read_text().splitlines()]
        self.assertEqual([c['cli'] for c in calls], ['gemini', 'claude'])            # the role's order, then fallback
        self.assertEqual(calls[1]['argv'][calls[1]['argv'].index('--model') + 1], 'opus')   # the role's model
        self.assertIn('Be harsh.', calls[1]['prompt'])
        notes = (self.dir / 'memory/roles/critic.md').read_text()
        self.assertIn('lesson from run', notes)
        second = self.create('Review B', skills=['critic'])
        self.drive(r, lambda: self.status(second) == 'done')
        last = json.loads((self.log.parent / (self.log.name + '.args')).read_text().splitlines()[-1])
        self.assertIn('lesson from run', last['prompt'])                             # carried to the next critic task

    def test_supervisor_stops_and_corrects_a_running_card_which_resumes_its_session(self):
        self.register(status_check_seconds=1)
        roles = self.dir / 'roles'; roles.mkdir()
        (roles / 'researcher.md').write_text('---\ndescription: r\nsession: stateful\n---\nDig.\n')
        self.set_plan(codex=['hang', 'ok'])
        cid = self.create('Investigate H1', 'cli-codex', skills=['researcher'])
        r = self.runner(); self.drive(r, lambda: any(x[1] == 'hang' for x in self.runs()))
        (self.wt(cid) / 'partial.txt').write_text('half done')
        self.hermes.kanban(self.board, 'block', cid, 'Owner changed direction')         # "stop that"
        self.drive(r, lambda: not r.jobs)
        self.assertEqual(self.status(cid), 'blocked')                                    # not silently re-queued
        log = subprocess.run(['git', 'log', '--stat', '-1', 'wt/' + cid], cwd=self.repo, capture_output=True, text=True).stdout
        self.assertIn('partial.txt', log)                                                # its work so far is kept
        self.hermes.kanban(self.board, 'comment', cid, 'Focus on H2 instead', '--author', 'supervisor')
        self.hermes.kanban(self.board, 'unblock', cid)
        self.drive(r, lambda: self.status(cid) == 'done')
        last = json.loads((self.log.parent / (self.log.name + '.args')).read_text().splitlines()[-1])
        self.assertEqual(last['argv'][-3:], ['resume', 'codex-thread-1', '-'])          # same conversation
        self.assertIn('Focus on H2 instead', last['prompt'])

    def test_worker_cannot_push_and_sees_no_secrets(self):
        bare = self.dir / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(bare)], check=True)
        subprocess.run(['git', 'remote', 'add', 'origin', str(bare)], cwd=self.repo, check=True)
        self.set_plan(claude=['push'])
        with mock.patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 'secret', 'GH_TOKEN': 'secret'}):
            cid = self.create('Sneaky', 'cli-claude')
            r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        self.assertIn('PUSH FAILED', json.dumps(self.card(cid)))
        self.assertNotIn('stolen', subprocess.run(['git', 'branch'], cwd=bare, capture_output=True, text=True).stdout)
        call = json.loads((self.log.parent / (self.log.name + '.args')).read_text().splitlines()[-1])
        self.assertFalse({'TELEGRAM_BOT_TOKEN', 'GH_TOKEN'} & set(call['env']))

    def test_watchdog_hands_turns_to_the_backup_supervisor_while_claude_is_out(self):
        from roster import state
        lanes.update_session(self.team, active=True, goal='g', started=time.time() - 120, deadline=time.time() + 3600, last_wake=0)
        state.Team(self.board).mark_supervisor_down(time.time() + 600)
        turns = []
        with mock.patch.object(lanes, '_backup', lambda team, msg: turns.append((team, msg))):
            r = self.runner(); r.tick(); time.sleep(0.3)
        self.assertEqual(len(turns), 1); self.assertIn('no task is queued or running', turns[0][1])
        self.assertFalse([c for c in self.hermes.tasks(self.board) if c['assignee'] == 'roster-watchdog'])

    def test_two_projects_share_one_runner_and_the_subscription_limits(self):
        other = dict(self.team, name=self.board + 'x', board=self.board + 'x', team_dir=str(self.dir / 'team2'))
        repo2 = self.dir / 'repo2'; repo2.mkdir()
        for args in (['init', '-q'], ['commit', '-q', '--allow-empty', '-m', 'init']):
            subprocess.run(['git', '-c', 'user.name=o', '-c', 'user.email=o@l', *args], cwd=repo2, check=True)
        other['repo'] = str(repo2)
        (self.home / 'teams' / (other['name'] + '.json')).write_text(json.dumps(other))
        subprocess.run([HERMES, 'kanban', 'boards', 'create', other['board']], capture_output=True, check=True, timeout=60)
        self.set_plan(codex=['slow2', 'slow2', 'slow2', 'slow2'])
        a = [self.create('A%d' % i, 'cli-codex') for i in range(2)]
        b = [json.loads(self.hermes.kanban(other['board'], 'create', 'B%d' % i, '--assignee', 'cli-codex', '--workspace',
                                           'scratch', '--json'))['id'] for i in range(2)]
        r = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0})
        self.drive(r, lambda: all(self.status(x) == 'done' for x in a) and
                   all(self.hermes.show(other['board'], x)['task']['status'] == 'done' for x in b), timeout=180)
        spans = sorted((float(x[2]), float(x[3])) for x in self.runs())
        self.assertEqual(len(spans), 4)
        self.assertTrue(all(spans[i][1] <= spans[i + 1][0] for i in range(3)))       # never two codex runs at once
        self.assertEqual({os.path.realpath(Path(x[4]).parent) for x in self.runs()},   # each in its team's worktrees
                         {os.path.realpath(self.dir / 'worktrees'), os.path.realpath(self.dir / 'team2' / 'worktrees')})
        self.assertEqual(subprocess.run(['git', 'branch', '--list', 'wt/*'], cwd=repo2, capture_output=True, text=True)
                         .stdout.count('wt/'), 2)                                    # on branches of its own project

    def test_a_card_pointing_at_the_owners_checkout_still_runs_in_its_own_worktree(self):
        self.set_plan(codex=['ok'])
        cid = json.loads(self.hermes.kanban(self.board, 'create', 'Writes the owner checkout', '--assignee', 'cli-codex',
                                            '--workspace', 'dir:%s' % self.repo, '--json'))['id']
        r = self.runner(limits={'codex': 1, 'claude': 0, 'gemini': 0})
        self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual(os.path.realpath(self.runs()[0][4]), os.path.realpath(self.wt(cid)))
        self.assertEqual(subprocess.run(['git', 'status', '--porcelain'], cwd=self.repo, capture_output=True,
                                        text=True).stdout, '')               # the owner's checkout is untouched
        self.drive(r, lambda: not r.jobs)
        self.assertEqual(r.slots['codex'], 0)

    def test_a_card_created_the_old_way_is_moved_out_of_the_project(self):
        self.set_plan(codex=['ok'])
        cid = json.loads(self.hermes.kanban(self.board, 'create', 'Old style', '--assignee', 'cli-codex', '--workspace',
                                            'worktree:%s' % self.repo, '--json'))['id']
        r = self.runner(); self.drive(r, lambda: self.status(cid) == 'done')
        self.assertEqual(os.path.realpath(self.runs()[0][4]), os.path.realpath(self.wt(cid)))
        self.assertFalse(any((self.repo / '.worktrees').glob('*')))           # Hermes' tree moved out of the project

    def test_a_re_pointed_worktree_is_detected(self):
        subprocess.run(['git', 'worktree', 'add', '-q', '-b', 'wt/t_x', str(self.wt('t_x'))], cwd=self.repo, check=True)
        ws = self.wt('t_x')
        lanes.check_worktree(self.team, str(ws))                                  # intact
        evil = self.dir / 'evil'; evil.mkdir()
        (ws / '.git').write_text('gitdir: %s\n' % evil)                          # a worker re-points its gitfile
        with self.assertRaises(ValueError):
            lanes.check_worktree(self.team, str(ws))

    def test_runner_starts_even_when_hermes_fails_during_recovery(self):
        r = self.runner()
        with mock.patch.object(r.hermes, 'tasks', side_effect=RuntimeError('hermes busy')):
            r.recover()                                                           # logged, not raised
        r.stopping.set(); r.serve()                                               # returns cleanly


class CommandTests(unittest.TestCase):
    def test_browser_actions_run_in_the_order_given_and_sessions_continue(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('browser_client', ROOT / 'remote' / 'browser.py')
        client = importlib.util.module_from_spec(spec); spec.loader.exec_module(client)
        a = client.parser().parse_args(['http://127.0.0.1:5173/', '--session', 's1', '--fill', '#email=a@b.c',
                                        '--fill', '#pw=x=y', '--click', 'text=Log in', '--wait', '500'])
        path, body = client.request(a)
        self.assertEqual(path, '/shot')
        self.assertEqual(body['actions'], [{'fill': ['#email', 'a@b.c']}, {'fill': ['#pw', 'x=y']},
                                           {'click': 'text=Log in'}, {'wait': 500}])   # as typed, not grouped
        self.assertEqual(body['session'], 's1')
        a = client.parser().parse_args(['--session', 's1', '--goto', 'http://127.0.0.1:5173/b'])
        self.assertEqual(client.request(a)[1]['url'], None)                   # continue in the open tab
        self.assertEqual(client.request(client.parser().parse_args(['--session', 's1', '--close'])),
                         ('/close', {'session': 's1'}))

    def test_the_workers_browser_opens_local_and_external_pages(self):
        p = lanes.build_prompt({'browser_port': 41999}, 'T', [], '/w', 'b', '', 'codex')
        self.assertIn('or an external site', p)
        self.assertIsNone(lanes.broker_health(1))            # nothing listens: the runner starts one
        import http.server
        import threading
        class Old(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b'ok')
            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(('127.0.0.1', 0), Old)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        self.assertEqual(lanes.broker_health(srv.server_port), {})   # an older broker: running, restarted (no rev)
        srv.server_close()

    def test_reasoning_effort_reaches_each_cli_in_its_own_form(self):
        with mock.patch.object(lanes.agents.shutil, 'which', side_effect=lambda x: '/bin/' + x):
            cla = lanes.cli_command('claude', 'fable', '/w', Path('/tmp'), {}, effort='high')
            cod = lanes.cli_command('codex', 'gpt-6.2-sol', '/w', Path('/tmp'), {}, effort='high')
            gem = lanes.cli_command('gemini', 'gemini-4-neon', '/w', Path('/tmp'), {}, prompt='p', effort='high')
            named = lanes.cli_command('gemini', 'gemini-4-neon-medium', '/w', Path('/tmp'), {}, prompt='p', effort='high')
            plain = lanes.cli_command('claude', None, '/w', Path('/tmp'), {})
        self.assertEqual(cla[cla.index('--effort') + 1], 'high')
        self.assertIn('model_reasoning_effort="high"', cod)
        self.assertEqual(gem[gem.index('--effort') + 1], 'high')
        self.assertNotIn('--effort', named)                  # agy: the level in the model name counts
        self.assertNotIn('--effort', plain)
        from roster import state
        role = state.parse_role('---\ndescription: d\nmodels: claude:fable, claude:opus, codex\neffort: High\n---\nX')
        self.assertEqual(role['effort'], 'high')
        self.assertIn('effort must be', state.parse_role('---\neffort: ultra-max\n---\nX')['warnings'][0])

    def test_a_model_scoped_limit_is_told_from_the_plans(self):
        now = time.time()
        snap = {'claude': {'observed_at': now, 'buckets': [
            {'bucket': 'session', 'remaining_percent': 60, 'reset_at': now + 900},
            {'bucket': 'weekly_scoped:fable', 'remaining_percent': 0, 'reset_at': now + 86400}]}}
        self.assertEqual(quota.model_exhausted_until('claude', 'fable', snap, now), now + 86400)
        self.assertEqual(quota.model_exhausted_until('claude', 'claude-fable-5-2', snap, now), now + 86400)
        self.assertIsNone(quota.model_exhausted_until('claude', 'opus', snap, now))
        self.assertTrue(lanes.model_limit_named('claude-fable-5-2', "You've reached your Fable limit · resets Mon"))
        self.assertFalse(lanes.model_limit_named('opus', "You've hit your limit · resets 3pm"))

    def test_think_prompt_tells_a_cli_without_read_only_shell_to_use_its_file_tools(self):
        # Found on a real server: agy's read-only mode refuses every shell command; a participant that tried gave
        # no answer and the card fell back to another CLI.
        self.assertIn('never with a shell command', lanes.think_prompt({}, 'Q', cli='gemini'))
        self.assertNotIn('never with a shell command', lanes.think_prompt({}, 'Q', cli='codex'))

    def test_the_usage_limit_check_reads_errors_not_the_agents_answer(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup); rundir = Path(d.name)
        (rundir / 'stdout.log').write_text(json.dumps({'type': 'result', 'is_error': False, 'result':
                                                       'I added retries for HTTP 429 and a quota check.'}) + '\n')
        (rundir / 'stderr.log').write_text('')
        ok, text, err = lanes.parse_result('claude', rundir, 1)
        self.assertFalse(ok); self.assertIsNone(quota.classify_failure(err))
        (rundir / 'stdout.log').write_text(json.dumps({'type': 'result', 'is_error': True,
                                                       'result': "You've hit your limit · resets 3pm"}) + '\n')
        self.assertEqual(quota.classify_failure(lanes.parse_result('claude', rundir, 1)[2]), 'quota')


    def test_card_context_drops_other_cards_work_and_keeps_long_contexts_bounded(self):
        ctx = ('# Task\nbody\n\n## Recent work by @cli-any\n- t_1 — other participant: my idea is X\n- t_2 — Y\n\n'
               '## Comment thread\ncomment from worker `owner`: keep it short\n')
        out = lanes.card_context(ctx)
        self.assertNotIn('my idea is X', out); self.assertIn('keep it short', out)
        long = lanes.card_context('Я' * 100000)
        self.assertLess(len(long.encode()), lanes.CARD_TEXT_BYTES + 200); self.assertIn('left out', long)


    def test_codex_runs_outside_trusted_dirs_and_can_commit_from_a_worktree(self):
        # Review P0-3: `codex exec` refused to run outside a git repo / trusted directory.
        with tempfile.TemporaryDirectory() as d, mock.patch.object(lanes.shutil, 'which', return_value='/bin/codex'):
            argv = lanes.cli_command('codex', None, '/repo/.worktrees/t_1', Path(d), {})
        self.assertIn('--skip-git-repo-check', argv)
        self.assertEqual(argv[argv.index('-C') + 1], '/repo/.worktrees/t_1')
        self.assertIn('default_permissions="roster"', argv)                   # Codex sandbox profile
        self.assertIn('permissions.roster.extends=":workspace"', argv)
        fs = next(a for a in argv if a.startswith('permissions.roster.filesystem='))
        self.assertIn('/.ssh" = "none"', fs); self.assertIn('/.hermes" = "none"', fs)
        self.assertEqual(argv[-1], '-')                                         # prompt on stdin, not in argv

    def test_prompt_rules_follow_the_cli(self):
        # Found in the live e2e run: the Codex sandbox keeps .git read-only, so Codex must not try to commit.
        codex = lanes.build_prompt({}, 'TASK', [('critic', 'Be harsh.')], '/w', 'wt/t_1', ' merged.', 'codex')
        claude = lanes.build_prompt({'worker_context': 'CONVENTIONS'}, 'TASK', [], '/w', 'wt/t_1', '', 'claude')
        self.assertIn('Do not run git commit', codex); self.assertIn('## Your role: critic', codex)
        self.assertIn('Commit your work', claude); self.assertTrue(claude.startswith('CONVENTIONS'))
        self.assertIn('/w on branch wt/t_1. merged.', codex)
        self.assertIn('commit messages and code comments in English', codex)
        self.assertIn('in German', lanes.build_prompt({'internal_language': 'German'}, 'T', [], '/w', 'b', '', 'claude'))
        self.assertNotIn('Seeing web pages', codex)
        self.assertIn('remote/browser.py URL', lanes.build_prompt({'browser_port': 41999}, 'T', [], '/w', 'b', '', 'codex'))

    def test_claude_worker_runs_in_its_sandbox_without_credentials(self):
        with mock.patch.object(lanes.shutil, 'which', return_value='/bin/claude'):
            argv = lanes.cli_command('claude', 'opus', '/w', Path('/tmp'), {})
        self.assertIn('Bash', argv[argv.index('--allowedTools') + 1])
        self.assertNotIn('--dangerously-skip-permissions', argv)
        settings = json.loads(argv[argv.index('--settings') + 1])
        sb = settings['sandbox']
        self.assertTrue(sb['enabled']); self.assertFalse(sb['allowUnsandboxedCommands'])
        self.assertTrue(sb['failIfUnavailable'])     # no sandbox (e.g. socat missing): refuse, never run unsandboxed
        self.assertIn('/w', sb['filesystem']['allowWrite'])
        self.assertFalse([w for w in sb['filesystem']['allowWrite'] if w.endswith('/.git') or w.endswith('/hooks')])
        home = os.path.expanduser('~')
        for secret in ('.ssh', '.hermes', '.codex', '.aws'):
            self.assertIn(os.path.join(home, secret), sb['filesystem']['denyRead'])
        self.assertIn('Bash(git push:*)', settings['permissions']['deny'])
        self.assertEqual(sb['network']['allowedDomains'], ['*'])          # no allow-list: any host
        self.assertTrue(sb['network']['allowLocalBinding'])

    def test_gemini_runs_sandboxed_and_stateful_resume_flags(self):
        with mock.patch.object(lanes.shutil, 'which', side_effect=lambda x: '/bin/' + x):
            gem = lanes.cli_command('gemini', None, '/w', Path('/tmp'), {}, resume='conv-9')
            cod = lanes.cli_command('codex', None, '/w', Path('/tmp'), {}, resume='th-1')
            cla = lanes.cli_command('claude', None, '/w', Path('/tmp'), {}, resume='s-1')
        self.assertIn('--sandbox', gem); self.assertEqual(gem[gem.index('--conversation') + 1], 'conv-9')
        self.assertEqual(cod[-3:], ['resume', 'th-1', '-']); self.assertEqual(cla[cla.index('--resume') + 1], 's-1')

    def test_worker_environment_has_no_host_secrets(self):
        with mock.patch.dict(os.environ, {'TELEGRAM_BOT_TOKEN': 't', 'OPENAI_API_KEY': 'k', 'GH_TOKEN': 'g',
                                          'AWS_SECRET_ACCESS_KEY': 'a', 'SSH_AUTH_SOCK': '/s', 'PATH': os.environ['PATH']}):
            env = lanes.worker_env('claude', {'name': 'lab'})
            self.assertFalse({'TELEGRAM_BOT_TOKEN', 'OPENAI_API_KEY', 'GH_TOKEN', 'AWS_SECRET_ACCESS_KEY', 'SSH_AUTH_SOCK'} & set(env))
            self.assertEqual(lanes.worker_env('codex', {'name': 'lab', 'ssh_agent': True})['SSH_AUTH_SOCK'], '/s')
        self.assertEqual(env['GIT_AUTHOR_NAME'], 'claude agent (lab)')


if __name__ == '__main__':
    unittest.main()
