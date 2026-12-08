"""Quota parsing and failure classification, with phrases taken from the installed CLI binaries."""
import sys
import tempfile
import json
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from roster import agents, quota  # noqa: E402

REAL_LIMIT_MESSAGES = [  # strings found in claude 2.1.337 / codex 0.174.0 / agy 1.5.25
    "You've hit your limit · resets 3pm (Europe/Berlin)",         # Claude Code composes this from the 429
    "You're out of usage until Monday",
    "Usage limit reached · set to continue automatically at 15:00",
    "5-hour limit reached ∙ resets 3pm",
    "Fable limit reached · continuing on Opus",
    "API Error: Request rejected (429)",
    "You've hit your usage limit. Upgrade to Plus to continue using Codex (https://chatgpt.com/explore/plus)",
    "You've hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits",
    '{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}',
    '5-hour third-party usage limit reached',
    'You have exhausted your capacity on this model',
]


class QuotaTests(unittest.TestCase):
    def test_real_usage_limit_messages_are_recognised(self):
        # Review P0-2: the previous classifier missed every current Claude Code wording.
        for msg in REAL_LIMIT_MESSAGES:
            self.assertEqual(quota.classify_failure(msg), 'quota', msg)

    def test_capacity_and_unrelated_failures(self):
        self.assertEqual(quota.classify_failure('overloaded_error: Overloaded'), 'capacity')
        self.assertEqual(quota.classify_failure('We are experiencing high demand'), 'capacity')
        self.assertIsNone(quota.classify_failure('Traceback: KeyError in tests/test_x.py'))
        self.assertIsNone(quota.classify_failure(''))

    def test_parsers(self):
        codex = agents.get('codex').parse_quota({'ordinaryUsageAllowed': True, 'rateLimitsByLimitId': {'codex': {
            'primary': {'usedPercent': 25, 'resetsAt': 1797067981}, 'secondary': None}}})
        self.assertEqual(codex, [{'bucket': 'codex:primary', 'remaining_percent': 75, 'reset_at': 1797067981}])
        claude = agents.get('claude').parse_quota([{'usage_report': {'rate_limits': {'limits': [
            {'kind': 'session', 'percent': 7}, {'kind': 'weekly_scoped', 'percent': 97, 'scope': {'model': {'display_name': 'Opus'}}}]}}},
            {'type': 'result', 'is_error': False, 'num_turns': 0, 'duration_api_ms': 0}])
        self.assertEqual([b['remaining_percent'] for b in claude], [93, 3]); self.assertEqual(claude[1]['bucket'], 'weekly_scoped:opus')
        with self.assertRaises(ValueError):  # anything that consumed a model turn is not a usage report
            agents.get('claude').parse_quota([{'usage_report': {'rate_limits': {'limits': []}}}, {'type': 'result', 'num_turns': 1}])
        gem = agents.get('gemini').parse_quota({'status': 'SUCCESS', 'command': {'data': {'groups': [{'buckets': [
            {'id': 'gemini-weekly', 'remaining_fraction': 0.5, 'reset_time': '2026-12-13T11:57:23Z'}]}]}}})
        self.assertEqual(gem[0]['remaining_percent'], 50)

    def test_exhaustion_uses_fresh_observations_only(self):
        now = time.time()
        snap = {'codex': {'observed_at': now, 'buckets': [{'bucket': 'w', 'remaining_percent': 0, 'reset_at': now + 900}]},
                'claude': {'observed_at': now - 7200, 'buckets': [{'bucket': 's', 'remaining_percent': 0, 'reset_at': now + 900}]},
                'gemini': {'observed_at': now, 'buckets': [{'bucket': 'w', 'remaining_percent': 0, 'reset_at': now - 5}]}}
        self.assertEqual(quota.exhausted_until('codex', snap, now), now + 900)
        self.assertIsNone(quota.exhausted_until('claude', snap, now))   # stale: unknown, not exhausted
        self.assertIsNone(quota.exhausted_until('gemini', snap, now))   # already reset
        self.assertIn('codex [0 min ago]: w 0%', quota.summary(snap, now))
        scoped = {'claude': {'observed_at': now, 'buckets': [
            {'bucket': 'weekly_scoped:fable', 'remaining_percent': 0, 'reset_at': now + 900},
            {'bucket': 'weekly_all', 'remaining_percent': 40, 'reset_at': now + 900}]}}
        self.assertIsNone(quota.exhausted_until('claude', scoped, now))  # one model's limit does not stop the CLI

    def test_claude_reserve_is_left_to_the_supervisors(self):
        now = time.time()
        snap = {'claude': {'observed_at': now, 'buckets': [{'bucket': 'session', 'remaining_percent': 15, 'reset_at': now + 900},
                                                          {'bucket': 'weekly_scoped:opus', 'remaining_percent': 1, 'reset_at': None}]}}
        self.assertTrue(quota.below('claude', 20, snap, now))
        self.assertFalse(quota.below('claude', 10, snap, now))          # model-scoped buckets do not count
        self.assertFalse(quota.below('claude', 0, snap, now))           # 0 disables the reserve
        self.assertFalse(quota.below('claude', 20, {'claude': {**snap['claude'], 'observed_at': now - 7200}}, now))
        from roster import lanes
        with tempfile.TemporaryDirectory() as d, mock.patch.object(quota, 'SNAPSHOT', Path(d) / 'q.json'), \
                mock.patch.object(agents.shutil, 'which', return_value='/bin/x'):
            (Path(d) / 'q.json').write_text(json.dumps(snap))
            r = lanes.Runner(hermes=object(), config={**lanes.DEFAULTS, 'agents': ['claude', 'codex']})
            self.assertFalse(r.available('claude')); self.assertTrue(r.available('codex'))   # Supervisor's agent: 20%
            self.assertFalse(r.available('gemini'))                                          # not configured
            r.config['agents'] = {'claude': {'reserve_percent': 0}, 'codex': {}}
            self.assertTrue(r.available('claude'))

    def test_the_host_configures_its_agents(self):
        with mock.patch.object(agents.shutil, 'which', return_value='/bin/x'):
            self.assertEqual(agents.configured({'agents': ['claude', 'codex']}),
                             {'claude': {'limit': 5, 'reserve_percent': 20.0}, 'codex': {'limit': 5, 'reserve_percent': 0.0}})
            cfg = {'agents': {'codex': {'limit': 8}, 'claude': {'limit': 0}, 'gpt-cli': {}}}
            self.assertEqual(agents.names(cfg), ['codex'])                       # limit 0: no workers
            self.assertEqual(agents.supervisor(cfg), 'claude')                    # but still the Supervisor
            self.assertEqual(agents.unknown(cfg), ['gpt-cli'])
            self.assertEqual(agents.backups({'agents': ['claude', 'codex']}), ['codex'])
            self.assertIsNone(agents.supervisor({'agents': ['codex', 'gemini']}))
            self.assertEqual(agents.names({}), list(agents.DRIVERS))            # nothing configured: what is installed
        with mock.patch.object(agents.shutil, 'which', side_effect=lambda x: '/bin/x' if x == 'codex' else None):
            self.assertEqual(agents.names({}), ['codex'])

    def test_refresh_keeps_previous_observation_on_error(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(quota, 'HOME', Path(d)), \
                mock.patch.object(quota, 'SNAPSHOT', Path(d) / 'q.json'):
            quota.refresh(('codex',), fetcher=lambda p: [{'bucket': 'w', 'remaining_percent': 40, 'reset_at': None}])
            def broken(p): raise TimeoutError('cli hung')
            snap = quota.refresh(('codex',), fetcher=broken)
            self.assertEqual(snap['codex']['buckets'][0]['remaining_percent'], 40)
            self.assertIn('TimeoutError', snap['codex']['error'])

    def test_api_keys_never_reach_the_cli(self):
        env = quota.clean_env({'PATH': '/bin', 'OPENAI_API_KEY': 'sk', 'ANTHROPIC_API_KEY': 'x', 'GEMINI_API_KEY': 'g'})
        self.assertEqual(env, {'PATH': '/bin'})


if __name__ == '__main__':
    unittest.main()
