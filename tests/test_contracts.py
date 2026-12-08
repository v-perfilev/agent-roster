"""Contracts with the INSTALLED official CLIs and Hermes: every flag, subcommand and hook we rely on exists.

Read-only: `--help`, source inspection, and one codex start with an empty CODEX_HOME (no credentials, so no
model request is possible). Skipped for tools that are not installed.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from support import slow  # noqa: E402
from roster import agents, lanes  # noqa: E402


def help_text(*argv):
    r = subprocess.run(list(argv), capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    return r.stdout + r.stderr


@slow
class CliContracts(unittest.TestCase):
    @unittest.skipUnless(shutil.which('claude'), 'claude not installed')
    def test_claude_code_flags(self):
        h = help_text('claude', '--help')
        for flag in ('--print', '--output-format', '--permission-mode', '--allowedTools', '--settings', '--model', '--resume',
                     '--json-schema', '--strict-mcp-config', '--no-session-persistence', '--tools'):
            self.assertIn(flag, h)
        self.assertIn('acceptEdits', h)

    @unittest.skipUnless(shutil.which('codex'), 'codex not installed')
    def test_codex_exec_flags(self):
        h = help_text('codex', 'exec', '--help')
        for flag in ('--skip-git-repo-check', '--cd', '--output-last-message', '--output-schema', '--json', '--config', '--model'):
            self.assertIn(flag, h)

    @unittest.skipUnless(shutil.which('codex'), 'codex not installed')
    def test_codex_accepts_our_command_outside_trusted_directories(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d); ws = d / 'repo'; ws.mkdir(); home = d / 'codex-home'; home.mkdir(); run = d / 'run'; run.mkdir()
            subprocess.run(['git', 'init', '-q'], cwd=ws, check=True)
            argv = lanes.cli_command('codex', 'x', str(ws), run, {})
            env = {k: v for k, v in os.environ.items() if not k.endswith('API_KEY')}
            env['CODEX_HOME'] = str(home)  # no login: the run must stop before any model request
            p = subprocess.Popen(argv, cwd=str(d), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env=env, start_new_session=True)
            try:
                out, _ = p.communicate('hi', timeout=45)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, 9); out, _ = p.communicate()
        self.assertNotIn('Not inside a trusted directory', out)
        self.assertNotIn('unexpected argument', out)

    @unittest.skipUnless(shutil.which('codex') and sys.platform == 'darwin', 'codex seatbelt sandbox (macOS)')
    def test_codex_worker_profile_hides_credentials_but_allows_the_worktree(self):
        with tempfile.TemporaryDirectory() as d:
            argv = agents.get('codex').sandbox_command('codex', d, lanes.credential_paths()) + [  # noqa: E501
                    'sh', '-c', 'ls ~/.ssh ~/.hermes; echo ok > inside.txt && cat inside.txt; echo x > ~/.roster-probe']
            out = subprocess.run(argv, capture_output=True, text=True, timeout=60).stdout + \
                subprocess.run(argv, capture_output=True, text=True, timeout=60).stderr
        self.assertIn('.ssh: Operation not permitted', out); self.assertIn('.hermes: Operation not permitted', out)
        self.assertIn('ok', out); self.assertFalse(Path.home().joinpath('.roster-probe').exists())

    @unittest.skipUnless(shutil.which('agy'), 'agy not installed')
    def test_antigravity_flags(self):
        h = help_text('agy', '--help')
        for flag in ('--output-format', '--mode', '--model', '--print', 'usage', '--sandbox', '--conversation', '--json-schema'):
            self.assertIn(flag, h)
        self.assertRegex(h, r'--mode.*auto')


@slow
@unittest.skipUnless(shutil.which('hermes'), 'hermes not installed')
class HermesContracts(unittest.TestCase):
    def test_kanban_external_executor_protocol(self):
        need = {'claim': ['--ttl'], 'complete': ['--summary', '--metadata'], 'block': ['--kind'], 'reclaim': ['--reason'],
                'heartbeat': ['--note'], 'comment': ['--author'], 'context': [], 'archive': [],
                'notify-subscribe': ['--platform', '--chat-id', '--delivery-mode', 'wake', '--notifier-profile'],
                'list': ['--json', '--status'], 'create': ['--assignee', '--workspace', '--parent', '--skill', '--json']}
        for cmd, flags in need.items():
            h = help_text('hermes', 'kanban', cmd, '--help')
            self.assertIn('usage: hermes kanban ' + cmd, h)
            for flag in flags:
                self.assertIn(flag, h, '%s %s' % (cmd, flag))
        self.assertIn('--default-workdir', help_text('hermes', 'kanban', 'boards', 'create', '--help'))

    def test_profile_distribution_commands(self):
        self.assertIn('--force', help_text('hermes', 'profile', 'install', '--help'))
        self.assertIn('--force-config', help_text('hermes', 'profile', 'update', '--help'))

    def test_plugin_hooks_and_tool_kwargs_exist_in_installed_hermes(self):
        import ast
        import importlib.util
        import re
        src = Path.home() / '.hermes/hermes-agent'
        if not src.is_dir():
            self.skipTest('Hermes source not found')
        plugins = (src / 'hermes_cli/plugins.py').read_text()
        valid = next(ast.literal_eval(n.value) for n in ast.walk(ast.parse(plugins))
                     if isinstance(n, ast.AnnAssign) and getattr(n.target, 'id', '') == 'VALID_HOOKS')
        spec = importlib.util.spec_from_file_location('ah_plugin', ROOT / 'plugin/agent-roster/__init__.py')
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)

        class Ctx:
            profile_name = 'not-a-team'; hooks = {}; tools = []
            def register_hook(self, name, fn): self.hooks[name] = fn
            def register_tool(self, name, *a, **k): self.tools.append(name)
            def register_command(self, *a, **k): pass
        ctx = Ctx(); mod.register(ctx)
        self.assertLessEqual(set(ctx.hooks), valid)                      # every hook we use still exists
        manifest = (ROOT / 'plugin/agent-roster/plugin.yaml').read_text()
        for name in list(ctx.hooks) + ctx.tools:
            self.assertIn(name, manifest)
        version = re.search(r'Hermes Agent v(\d+\.\d+\.\d+)', help_text('hermes', '--version')).group(1)
        self.assertIn('v' + version, (ROOT / 'install.sh').read_text())  # the release install.sh pins
        # Payloads the plugin reads.
        api = (src / 'agent/api_request_hooks.py').read_text()
        for kw in ('provider=', 'model=', 'reason=', 'retryable=', 'retry_count=', 'max_retries='):
            self.assertIn(kw, api)
        reasons = (src / 'agent/error_classifier.py').read_text()
        for reason in ('rate_limit = "rate_limit"', 'billing = "billing"'):
            self.assertIn(reason, reasons)
        self.assertIn('"post_compaction", session_id=session_id', (src / 'agent/compaction_events.py').read_text())
        self.assertIn('plugin_user_context', (src / 'agent/turn_context.py').read_text())   # context kept in the turn
        # The card context section the runner removes, and the claim output it parses.
        self.assertIn('lines.append(f"## Recent work by @{task.assignee}")',
                      (src / 'hermes_cli/kanban_db_context.py').read_text())
        self.assertIn('print(f"Claimed {task.id}\\nWorkspace: {workspace}")', (src / 'hermes_cli/kanban.py').read_text())
        # Config keys rendered into every team profile.
        defaults = (src / 'hermes_cli/config_defaults.py').read_text()
        for key in ('"threshold_tokens"', '"nudge_interval"', '"background_review"', '"auto_subscribe_on_create"',
                    '"adopt_external_logins"', '"tool_search"', '"language"'):
            self.assertIn(key, defaults)
        # post_gateway_admission is documented to fire only for non-internal (genuine) inbound messages.
        hooks_doc = (src / 'website/docs/user-guide/features/hooks.md').read_text()
        self.assertRegex(hooks_doc, r'`post_gateway_admission`[^\n]*Admitted non-internal message')
        self.assertIn('bound_session_key', (src / 'gateway/session_context.py').read_text())


if __name__ == '__main__':
    unittest.main()
