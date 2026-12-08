import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roster import admin, gpu, lanes, quota  # noqa: E402


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True)


class InitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.projects = Path(self.tmp.name) / 'projects'; self.projects.mkdir()
        cwd = os.getcwd(); os.chdir(self.projects); self.addCleanup(os.chdir, cwd)

    def test_nothing_exists_yet(self):
        out = admin.init('research', install=False)
        research, agents = self.projects / 'research', self.projects / 'research-agents'
        self.assertEqual((out['project'], out['agents']), (str(research.resolve()), str(agents.resolve())))
        self.assertEqual(git(research, 'log', '--oneline').stdout.count('\n'), 1)            # empty first commit
        cfg = json.loads((agents / 'team.json').read_text())
        self.assertEqual((cfg['name'], cfg['project']), ('research', '../research'))
        self.assertEqual(sorted(p.stem for p in (agents / 'roles').glob('*.md')), ['critic', 'developer', 'tester'])
        self.assertNotIn('GPU', (agents / 'worker.md').read_text())                       # GPUs are added per team
        self.assertEqual(git(agents, 'status', '--porcelain').stdout, '')

    def test_existing_folders_are_used_not_overwritten(self):
        app = self.projects / 'webapp'; app.mkdir(); git(app, 'init', '-q')
        (app / 'app.py').write_text('x'); git(app, 'add', '-A')
        git(app, '-c', 'user.name=o', '-c', 'user.email=o@l', 'commit', '-qm', 'app')
        admin.init('webapp', project_path=str(app), agents_path=str(self.projects / 'webapp-agents'), install=False)
        self.assertEqual(git(app, 'log', '--oneline').stdout.count('\n'), 1)             # history untouched
        soul = self.projects / 'webapp-agents' / 'SOUL.md'; soul.write_text('my rules')
        out = admin.init('webapp', install=False)                                            # again: kept as is
        self.assertIn('kept the existing team configuration', ' '.join(out['done']))
        self.assertEqual(soul.read_text(), 'my rules')

    def test_long_form_and_refusals(self):
        out = admin.init('research', project_path='code/research', agents_name='research-team', install=False)
        self.assertTrue(out['agents'].endswith('code/research-team'))
        with self.assertRaisesRegex(ValueError, 'not nested'):
            admin.init('x', project_path='x', agents_path='x/agents', install=False)
        (self.projects / 'notgit').mkdir(); (self.projects / 'notgit' / 'f').write_text('x')
        with self.assertRaisesRegex(ValueError, 'not a git repository'):
            admin.init('notgit', install=False)
        (self.projects / 'y').mkdir(); (self.projects / 'y-agents').mkdir(); (self.projects / 'y-agents' / 'f').write_text('x')
        with self.assertRaisesRegex(ValueError, 'no team.json'):
            admin.init('y', install=False)
        with self.assertRaisesRegex(ValueError, 'project name'):
            admin.init('Bad Name', install=False)
        with self.assertRaisesRegex(ValueError, 'another project'):
            admin.init('other', agents_path='code/research-team', install=False)

    def test_init_inside_the_roster_checkout_puts_the_folders_next_to_it(self):
        checkout = self.projects / 'agent-roster'; checkout.mkdir()
        (checkout / 'templates').symlink_to(admin.ROOT / 'templates')
        os.chdir(checkout)
        with mock.patch.object(admin, 'ROOT', checkout.resolve()):
            out = admin.init('research', install=False)
        self.assertEqual(out['project'], str((self.projects / 'research').resolve()))
        self.assertFalse((checkout / 'research').exists())

    def test_reconfigure_after_editing_the_team_folder(self):
        admin.init('webapp', install=False)
        agents = self.projects / 'webapp-agents'
        (agents / 'roles' / 'tester.md').unlink()                                       # roles are plain files
        (agents / 'roles' / 'designer.md').write_text(
            '---\ndescription: UI\nmodels: claude:opus, gpt-5\nsession: stateful\n---\nDesign.\n')
        home = Path(self.tmp.name) / 'roster'; (home / 'teams').mkdir(parents=True)
        (home / 'teams' / 'webapp.json').write_text(json.dumps({'name': 'webapp', 'team_dir': str(agents)}))
        with mock.patch.object(quota, 'HOME', home), \
                mock.patch('roster.install.install', return_value={'team': 'webapp'}) as apply:
            out = admin.reconfigure('webapp')
            self.assertIn('Roles: critic, designer, developer', out)
            self.assertIn("warning: role designer: unknown CLI 'gpt-5'", out)                # typos are reported
            admin.reconfigure(str(agents))                                               # or by folder
            self.assertEqual([c.args[0] for c in apply.call_args_list], [agents, agents.resolve()])
            with self.assertRaisesRegex(ValueError, 'no team "nope"'):
                admin.reconfigure('nope')


class StatusTests(unittest.TestCase):
    def test_one_readable_overview(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            home = Path(d); (home / 'teams').mkdir()
            (home / 'lanes.json').write_text(json.dumps({'updated': time.time(), 'teams': {'webapp': {'done': 3, 'ready': 1}},
                                                         'cooldown': {'codex': time.time() + 600}}))
            with mock.patch.object(quota, 'HOME', home), mock.patch.object(lanes, 'HOME', home), \
                    mock.patch.object(lanes, 'load_teams', lambda: [{'name': 'webapp'}]), \
                    mock.patch.object(lanes, 'session_path', lambda t: home / 'none.json'), \
                    mock.patch.object(quota, 'summary', lambda: 'claude: 40% used'):
                out = admin.status()
        self.assertIn('Lane runner: running', out); self.assertIn('codex until', out)
        self.assertIn('Team webapp: no work session; board: done 3, ready 1', out)
        self.assertIn('owner chat unknown: write the team\'s bot one message', out)
        self.assertIn('Quota:\nclaude: 40% used', out)


class GpuTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(gpu, 'DIR', Path(self.tmp.name)); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(gpu, 'check', lambda team, name, install=True: '%s ready: 2× GPU' % name)
        p.start(); self.addCleanup(p.stop)

    def test_provider_ssh_commands_are_understood(self):
        for spec, want in (('ssh -p 2222 root@203.0.113.10 -L 8080:localhost:8080', ('root', '203.0.113.10', 2222)),
                           ('root@203.0.113.10:2222', ('root', '203.0.113.10', 2222)),
                           ('root@gpu.example -p 2222', ('root', 'gpu.example', 2222)),
                           ('ssh -p2222 -i ~/.ssh/k root@gpu.example.net', ('root', 'gpu.example.net', 2222)),
                           ('ubuntu@[2001:db8::1]', ('ubuntu', '2001:db8::1', 22))):
            self.assertEqual(gpu.parse(spec), want)
        for bad in ('root@1.2.3.4; rm -rf /', 'gpu.example', 'root@host -p 99999', ''):
            with self.assertRaises(ValueError):
                gpu.parse(bad)

    def test_machines_belong_to_a_team(self):
        self.assertIn('No GPU machines for research', gpu.command('research'))
        self.assertEqual(gpu.worker_section('webapp'), '')                                   # web team: no GPU text
        gpu.command('research', 'ssh -p 2222 root@1.2.3.4 -L 8080:localhost:8080')
        (Path(self.tmp.name) / 'research' / 'known_hosts.gpu').write_text('old key')
        out = gpu.command('research', 'ssh -p 40001 root@5.6.7.8')                              # rented machine changed
        self.assertIn('replaces root@1.2.3.4:2222', out)
        self.assertFalse((Path(self.tmp.name) / 'research' / 'known_hosts.gpu').exists())     # old host key forgotten
        gpu.command('research', 'add a100 root@9.9.9.9:22')
        cfg = gpu.config('research').read_text()
        self.assertIn('Host gpu\n  HostName 5.6.7.8', cfg); self.assertIn('Host a100\n  HostName 9.9.9.9', cfg)
        section = gpu.worker_section('research')
        self.assertIn('ssh -F %s' % gpu.config('research'), section)
        self.assertIn('`a100`', section); self.assertIn('`gpu`', section)
        self.assertIn('--gpus 0', section)                                  # CPU checks do not hold a GPU
        self.assertEqual(gpu.machines('webapp'), {})
        self.assertIn('removed', gpu.command('research', 'remove a100'))
        self.assertEqual(list(gpu.machines('research')), ['gpu'])
        self.assertIn('machine name', gpu.command('research', 'add ../x root@1.2.3.4'))
        gpu.command('research', 'add big root@9.9.9.8:22')
        self.assertIn('Which one?', gpu.command('research', 'remove'))
        gpu.command('research', 'remove big')
        self.assertIn('Machine gpu removed', gpu.command('research', 'remove'))      # the only one: no name needed
        with self.assertRaises(ValueError):
            gpu.team_dir('../etc')

    def test_unknown_team_is_an_error(self):
        from roster import __main__ as cli
        with tempfile.TemporaryDirectory() as d, mock.patch.object(quota, 'HOME', Path(d)), \
                mock.patch('sys.stderr'):
            self.assertEqual(cli.main(['gpu', 'nope', 'root@1.2.3.4']), 2)
        self.assertEqual(gpu.machines('nope'), {})

    def test_workers_of_a_gpu_team_get_the_machines(self):
        gpu.command('research', 'root@1.2.3.4:22')
        prompt = lanes.build_prompt({'gpu_section': gpu.worker_section('research')}, 'Train', [], '/w', 'b', '', 'codex')
        self.assertIn('## GPU machines', prompt)
        self.assertNotIn('GPU', lanes.build_prompt({'gpu_section': gpu.worker_section('webapp')}, 'UI', [], '/w', 'b', '', 'codex'))


if __name__ == '__main__':
    unittest.main()
