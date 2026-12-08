"""gpujob runs real detached processes with fake GPU ids (no GPU needed)."""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / 'remote/gpujob.py'


class GpuJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'root'; self.root.mkdir()
        (self.root / 'config.json').write_text(json.dumps({'devices': ['0', '1']}))
        self.cwd = Path(self.tmp.name) / 'work'; self.cwd.mkdir()
        self.env = {**os.environ, 'GPUJOB_ROOT': str(self.root), 'GPUJOB_POLL': '0.1'}
        self.addCleanup(self.cancel_all)

    def run_tool(self, *args, env=None):
        r = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env or self.env, timeout=60)
        if r.returncode:
            raise AssertionError(r.stderr)
        return json.loads(r.stdout) if r.stdout.strip().startswith(('{', '[')) else r.stdout

    def submit(self, name, code, gpus=1, *extra):
        return self.run_tool('submit', name, '--gpus', str(gpus), '--cwd', str(self.cwd), *extra, '--', sys.executable, '-c', code)

    def wait(self, name, wanted, limit=20):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            s = self.run_tool('status', name)
            if s['status'] in wanted:
                return s
            time.sleep(0.1)
        self.fail('%s never reached %s (last %s)' % (name, wanted, s))

    def cancel_all(self):
        for j in self.run_tool('list'):
            if j['status'] not in ('exited', 'failed', 'cancelled', 'timed_out', 'lost'):
                self.run_tool('cancel', j['name'])

    def test_runs_detached_and_reports_exit_and_logs(self):
        s = self.submit('a', 'import os; print("dev", os.environ["CUDA_VISIBLE_DEVICES"])')
        self.assertIn(s['status'], ('queued', 'running', 'exited'))
        s = self.wait('a', {'exited'}); self.assertEqual(s['exit_code'], 0); self.assertEqual(len(s['devices']), 1)
        self.assertIn('dev ' + s['devices'][0], self.run_tool('logs', 'a'))

    def test_resubmit_is_idempotent_and_conflicts_are_refused(self):
        first = self.submit('same', 'import time; time.sleep(3)')
        again = self.submit('same', 'import time; time.sleep(3)')
        self.assertEqual(first['runner_pid'], again['runner_pid'])
        with self.assertRaises(AssertionError):
            self.submit('same', 'print(1)')

    def test_job_survives_the_submitting_session(self):
        # The ssh session is the submitter's process group; kill it entirely.
        p = subprocess.Popen([sys.executable, str(TOOL), 'submit', 'surv', '--gpus', '0', '--cwd', str(self.cwd), '--',
                              sys.executable, '-c', 'import time; time.sleep(2); open("done","w").write("ok")'],
                             env=self.env, start_new_session=True, stdout=subprocess.PIPE)
        p.wait(timeout=30); os.killpg(p.pid, signal.SIGKILL) if p.poll() is None else None
        self.wait('surv', {'exited'}); self.assertEqual((self.cwd / 'done').read_text(), 'ok')

    def test_gpu_leases_are_exclusive_and_queue(self):
        for n in ('g1', 'g2', 'g3'):
            self.submit(n, 'import time; time.sleep(30)')
        a = self.wait('g1', {'running'}); b = self.wait('g2', {'running'})
        self.assertEqual(sorted(a['devices'] + b['devices']), ['0', '1'])
        time.sleep(0.5); self.assertEqual(self.run_tool('status', 'g3')['status'], 'queued')
        self.run_tool('cancel', 'g1'); c = self.wait('g3', {'running'})
        self.assertEqual(c['devices'], a['devices'])

    def test_busy_device_reported_by_nvidia_smi_is_skipped(self):
        env = {**self.env, 'GPUJOB_FAKE_BUSY': '0'}
        self.run_tool('submit', 'b', '--gpus', '1', '--cwd', str(self.cwd), '--', sys.executable, '-c', 'import time; time.sleep(30)', env=env)
        self.assertEqual(self.wait('b', {'running'})['devices'], ['1'])

    def test_cancel_stops_process_group(self):
        code = 'import subprocess,sys,time; subprocess.Popen([sys.executable,"-c","import time\\nwhile 1: open(\\"beat\\",\\"a\\").write(\\"x\\"); time.sleep(.05)"]); time.sleep(60)'
        self.submit('c', code); self.wait('c', {'running'}); time.sleep(0.5)
        self.assertEqual(self.run_tool('cancel', 'c')['status'], 'cancelled')
        size = (self.cwd / 'beat').stat().st_size; time.sleep(0.4)
        self.assertEqual((self.cwd / 'beat').stat().st_size, size)

    def test_deadline(self):
        self.submit('d', 'import time; time.sleep(60)', 1, '--max-hours', str(1 / 3600))
        self.assertEqual(self.wait('d', {'timed_out'})['status'], 'timed_out')

    def test_runner_death_with_job_gone_is_lost_not_success(self):
        self.submit('l', 'import time; time.sleep(60)'); s = self.wait('l', {'running'})
        os.kill(s['runner_pid'], signal.SIGKILL); os.killpg(s['pgid'], signal.SIGKILL); time.sleep(0.3)
        self.assertEqual(self.run_tool('status', 'l')['status'], 'lost')


if __name__ == '__main__':
    unittest.main()
