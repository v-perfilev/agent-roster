import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roster import preview, quota  # noqa: E402


def git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@l', *args], cwd=cwd, check=True,
                          capture_output=True, text=True)


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); d = Path(self.tmp.name)
        p = mock.patch.object(quota, 'HOME', d / 'home'); p.start(); self.addCleanup(p.stop)
        # no Tailscale and no Codex sandbox here: plain local servers
        p = mock.patch.object(preview, 'tailscale_host', lambda: None); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(preview, 'sandboxed', lambda argv, workdir: argv); p.start(); self.addCleanup(p.stop)
        self.repo = d / 'repo'; (self.repo / 'site').mkdir(parents=True); git(self.repo, 'init', '-q')
        (self.repo / 'site/index.html').write_text('v1'); git(self.repo, 'add', '-A'); git(self.repo, 'commit', '-qm', 'v1')
        self.v1 = git(self.repo, 'rev-parse', 'HEAD').stdout.strip()
        self.team = {'name': 'lab', 'repo': str(self.repo), 'preview': {'kind': 'static', 'root': 'site'}}
        self.addCleanup(lambda: [preview.stop(self.team, r['name']) for r in preview.records(self.team)])

    def get(self, url):
        return urllib.request.urlopen(url, timeout=5).read().decode()

    def test_preview_pins_the_commit_and_expires(self):
        stable = preview.start(self.team, 'stable', 'HEAD', hours=0)
        (self.repo / 'site/index.html').write_text('v2'); git(self.repo, 'commit', '-qam', 'v2')
        self.assertEqual(self.get(stable['url']), 'v1')            # later work does not change what the owner sees
        self.assertEqual(stable['commit'], self.v1)
        self.assertTrue(stable['url'].startswith('http://127.0.0.1:'))
        short = preview.start(self.team, 'variant-b', 'HEAD', hours=0.5)
        self.assertEqual(self.get(short['url']), 'v2')
        self.assertEqual({r['name'] for r in preview.records(self.team)}, {'stable', 'variant-b'})
        self.assertEqual(preview.cleanup(self.team, now=time.time() + 3600), ['variant-b'])
        self.assertEqual([r['name'] for r in preview.records(self.team)], ['stable'])   # permanent one stays
        self.assertTrue(preview.stop(self.team, 'stable'))
        self.assertEqual(preview.records(self.team), [])
        self.assertNotIn('preview', git(self.repo, 'worktree', 'list').stdout)   # checkouts removed

    def test_command_preview_crash_and_bad_input(self):
        rec = preview.start(self.team, 'dev', 'HEAD', recipe={'kind': 'command', 'command': [
            sys.executable, '-m', 'http.server', '{port}', '--bind', '127.0.0.1', '--directory', 'site']})
        self.assertEqual(self.get(rec['url']), 'v1')
        os.killpg(rec['pgid'], 9); time.sleep(0.3)
        self.assertEqual(preview.cleanup(self.team), ['dev'])     # a dead server is cleaned up
        with self.assertRaises(ValueError):
            preview.start(self.team, '../x', 'HEAD')
        with self.assertRaises(ValueError):
            preview.start(self.team, 'x', 'no-such-branch')
        with self.assertRaises(RuntimeError):
            preview.start(self.team, 'broken', 'HEAD', recipe={'kind': 'command', 'command': [sys.executable, '-c', 'pass']})
        self.assertEqual(preview.records(self.team), [])


    def test_private_address_permanent_restart_and_forwarder_restore(self):
        (quota.HOME).mkdir(parents=True, exist_ok=True)
        (quota.HOME / 'config.json').write_text(json.dumps({'preview_access': {'address': '::1'}}))  # stands in for 10.77.0.1
        r = preview.start(self.team, 'stable', 'HEAD', hours=0)
        self.assertTrue(r['private']); self.assertTrue(r['url'].startswith('http://[::1]:'))
        self.assertEqual(self.get(r['url']), 'v1')
        os.killpg(r['fwd_pgid'], 9); time.sleep(0.3)
        self.assertEqual(preview.cleanup(self.team), ['stable (private access restored)'])
        self.assertEqual(self.get(r['url']), 'v1')
        (self.repo / 'site/index.html').write_text('v2'); git(self.repo, 'commit', '-qam', 'v2')
        r = preview.records(self.team)[0]; os.killpg(r['pgid'], 9); os.killpg(r['fwd_pgid'], 9); time.sleep(0.3)  # "reboot"
        self.assertEqual(preview.cleanup(self.team), ['stable (restarted)'])
        self.assertEqual(preview.records(self.team)[0]['url'], r['url'])     # same bookmark
        self.assertEqual(self.get(r['url']), 'v1')                            # same commit, not the newer one
        # private network not up: the link is local and says so
        (quota.HOME / 'config.json').write_text(json.dumps({'preview_access': {'address': '10.254.254.1'}}))
        x = preview.start(self.team, 'other', 'HEAD', hours=1)
        self.assertFalse(x['private']); self.assertTrue(x['url'].startswith('http://127.0.0.1:'))

    def test_names_cannot_escape_and_static_root_stays_inside(self):
        victim = Path(self.tmp.name) / 'victim'; victim.mkdir()
        preview.start(self.team, 'p', 'HEAD', hours=1)                      # previews/<team> exists
        for bad in ('../../../victim', '..', '', 'A', 'x/y'):
            with self.assertRaises(ValueError):
                preview.stop(self.team, bad)
        self.assertTrue(victim.exists())
        with self.assertRaisesRegex(ValueError, 'inside the project'):
            preview.start(self.team, 'up', 'HEAD', recipe={'kind': 'static', 'root': '../..'})
        with self.assertRaisesRegex(ValueError, 'kind'):
            preview.start(self.team, 'c', 'HEAD', recipe={'kind': 'docker-run', 'file': 'x.yml'})
        with mock.patch('roster.containers.available', lambda cfg=None: False), \
                self.assertRaisesRegex(RuntimeError, 'rootless Docker'):
            preview.start(self.team, 'c', 'HEAD', recipe={'kind': 'compose', 'file': 'x.yml'})
        with self.assertRaises(ValueError):
            preview.start(self.team, 'o', '--output=/tmp/x')
        self.assertEqual([r['name'] for r in preview.records(self.team)], ['p'])
        self.assertNotIn('previews/lab/up', git(self.repo, 'worktree', 'list').stdout)   # failed start left nothing

    def test_no_sandbox_no_preview(self):
        with mock.patch.object(preview, 'sandboxed', side_effect=RuntimeError('codex is not installed')):
            with self.assertRaisesRegex(RuntimeError, 'codex'):
                preview.start(self.team, 'x', 'HEAD')
        self.assertEqual(preview.records(self.team), [])

    def test_failed_restart_of_a_permanent_preview_is_retried_not_lost(self):
        r = preview.start(self.team, 'stable', 'HEAD', hours=0)
        os.killpg(r['pgid'], 9); time.sleep(0.3)
        with mock.patch.object(preview, 'free_port', side_effect=RuntimeError('no free preview port')):
            out = preview.cleanup(self.team, now=1000)
        self.assertIn('restart failed', out[0])
        kept = preview.records(self.team)[0]
        self.assertEqual((kept['commit'], kept['failures'], kept['retry_at']), (self.v1, 1, 1060))
        self.assertEqual(preview.cleanup(self.team, now=1010), [])          # backing off
        self.assertEqual(preview.cleanup(self.team, now=1070), ['stable (restarted)'])
        self.assertEqual(self.get(preview.records(self.team)[0]['url']), 'v1')

    def test_pid_reuse_is_not_taken_for_a_live_preview(self):
        r = preview.start(self.team, 'p', 'HEAD', hours=1)
        rec = json.loads((preview.root(self.team) / 'p' / 'preview.json').read_text())
        rec['pstart'] = 'Mon Jan  1 00:00:00 2001'                           # same pid, different process
        (preview.root(self.team) / 'p' / 'preview.json').write_text(json.dumps(rec))
        self.assertFalse(preview.records(self.team)[0]['alive'])
        preview.kill_group(r['pgid'], rec['pstart'])                         # does not touch the real process
        self.assertIsNotNone(preview.process_start(r['pgid']))

    def test_steps_leave_no_processes_behind(self):
        marker = 'leftover-%d' % os.getpid()
        with open(os.devnull, 'wb') as log:
            rc = preview.run_step(['sh', '-c', '(trap "" TERM; exec -a %s sleep 30) & sleep 0.2' % marker],
                                  self.repo, log, dict(os.environ))
        self.assertEqual(rc, 0)
        time.sleep(0.3)
        self.assertNotIn(marker, subprocess.run(['ps', '-axo', 'args'], capture_output=True, text=True).stdout)


if __name__ == '__main__':
    unittest.main()


class ComposeCheckTests(unittest.TestCase):
    """What a compose file from the agents' work may and may not do (no Docker needed)."""

    def test_only_what_stays_inside_the_checkout_is_allowed(self):
        from roster import containers
        src = '/srv/p'
        ok = {'services': {'web': {'build': {'context': '/srv/p'}, 'ports': [{'host_ip': '127.0.0.1', 'published': '41001',
                                                                             'target': 8000}],
                                   'volumes': [{'type': 'bind', 'source': '/srv/p/data'}, {'type': 'volume'}]},
                           'db': {'image': 'postgres', 'volumes': [{'type': 'tmpfs'}]}}}
        self.assertEqual(containers.problems(ok, src), [])
        bad = {'services': {'web': {'privileged': True, 'network_mode': 'host', 'extra_hosts': ['h:host-gateway'],
                                    'ports': [{'host_ip': '0.0.0.0', 'published': '80'}, {'target': 9000}],
                                    'volumes': [{'type': 'bind', 'source': '/home/dev/.ssh'},
                                                {'type': 'bind', 'source': '/srv/p/../other'}],
                                    'build': {'context': '/', 'network': 'host'}, 'cap_add': ['SYS_ADMIN'],
                                    'devices': ['/dev/sda']}},
               'secrets': {'k': {'file': '/home/dev/.hermes/.env'}}, 'volumes': {'v': {'driver_opts': {'device': '/'}}}}
        found = ' | '.join(containers.problems(bad, src))
        for needle in ('privileged', 'network_mode=host', 'host-gateway', 'port 80 must', 'port 9000 must', '.ssh',
                       '/srv/p/../other', 'build context /', 'build network host', 'cap_add', 'devices', '.hermes/.env',
                       'volume v'):
            self.assertIn(needle, found)


def colima_socket():
    sock = Path.home() / '.colima' / 'default' / 'docker.sock'
    return 'unix://%s' % sock if sock.exists() else None


@unittest.skipUnless(os.environ.get('AGENT_ROSTER_FULL_TESTS') and (Path('/run/user/%d/docker.sock' % os.getuid()).exists()
                                                                    or colima_socket()), 'needs Docker (full suite)')
class ComposePreviewTests(unittest.TestCase):
    """A compose preview and the team's services on a real Docker (rootless on the server; colima on a Mac)."""

    def setUp(self):
        from roster import containers
        self.containers = containers
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup); d = Path(self.tmp.name)
        home = d / 'home'; home.mkdir()
        host = colima_socket() or 'unix:///run/user/%d/docker.sock' % os.getuid()
        (home / 'config.json').write_text(json.dumps({'containers': {'docker_host': host}}))
        p = mock.patch.object(quota, 'HOME', home); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(preview, 'tailscale_host', lambda: None); p.start(); self.addCleanup(p.stop)
        self.repo = d / 'repo'; self.repo.mkdir(); git(self.repo, 'init', '-q')
        (self.repo / 'compose.preview.yml').write_text(
            'services:\n  web:\n    image: python:3-alpine\n'
            '    command: ["sh", "-c", "echo lesson-v1 > /tmp/index.html && python -m http.server 8000 -d /tmp"]\n'
            '    ports: ["127.0.0.1:${PREVIEW_PORT}:8000"]\n')
        git(self.repo, 'add', '-A'); git(self.repo, 'commit', '-qm', 'v1')
        self.team = {'name': 'web-t%d' % (os.getpid() % 1000), 'repo': str(self.repo), 'team_dir': str(d / 'team'),
                     'preview': {'kind': 'compose', 'file': 'compose.preview.yml'}}
        self.addCleanup(lambda: [preview.stop(self.team, r['name']) for r in preview.records(self.team)])

    def test_compose_preview_runs_pinned_and_is_removed(self):
        rec = preview.start(self.team, 'lesson', 'HEAD', hours=1)
        self.assertEqual(urllib.request.urlopen(rec['url'], timeout=10).read().decode().strip(), 'lesson-v1')
        self.assertTrue(preview.records(self.team)[0]['alive'])
        self.assertTrue(preview.stop(self.team, 'lesson'))
        self.assertFalse(self.containers.running(rec['compose_project']))     # containers gone with the preview
        (self.repo / 'compose.preview.yml').write_text(
            'services:\n  web:\n    image: python:3-alpine\n    privileged: true\n    ports: ["8080:8000"]\n')
        git(self.repo, 'commit', '-qam', 'unsafe')
        with self.assertRaisesRegex(RuntimeError, 'refused.*privileged'):
            preview.start(self.team, 'bad', 'HEAD', hours=1)

    def test_team_services_are_kept_running_and_told_to_workers(self):
        team_dir = Path(self.team['team_dir']); team_dir.mkdir()
        (team_dir / 'services.yml').write_text(
            'services:\n  db:\n    image: python:3-alpine\n    command: ["python", "-m", "http.server", "5432"]\n'
            '    ports: ["127.0.0.1:55439:5432"]\n')
        team = dict(self.team, services='services.yml')
        self.addCleanup(lambda: self.containers.compose(team['name'] + '-services', 'down', '-v'))
        self.assertIn('started db', self.containers.ensure_services(team))
        self.assertIsNone(self.containers.ensure_services(team))               # running and unchanged: nothing to do
        self.assertIn('db: 127.0.0.1:55439', self.containers.services_section(team))
        from roster import lanes
        self.assertIn('Development services', lanes.build_prompt(
            dict(team, services_section=self.containers.services_section(team)), 'T', [], '/w', 'b', '', 'codex'))
