#!/usr/bin/env python3
"""Full test suite: the quick tests plus the integration tests against the real Hermes and the installed agent CLIs,
run by several worker processes from one queue (each test has its own Hermes home, board, repository and fake CLIs).

    python3 tests/run_full.py [-j 4]

Run it before merging to main and after updating Hermes or an agent CLI. No model is called.
"""
import argparse
import io
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FIRST = ('LaneRunnerTests', 'InstallTests', 'CliContracts')   # the long ones start first, the short ones fill the gaps
SLOW = FIRST + ('HermesContracts',)


def test_ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from test_ids(item)
        else:
            yield item.id()


def setup_worker():
    os.environ['AGENT_ROSTER_FULL_TESTS'] = '1'
    os.chdir(TESTS)
    sys.path.insert(0, str(TESTS))


def run_job(ids):
    out = io.StringIO()
    start = time.time()
    result = unittest.TextTestRunner(stream=out, verbosity=0).run(unittest.defaultTestLoader.loadTestsFromNames(ids))
    return ids, result.wasSuccessful(), len(result.skipped), out.getvalue(), time.time() - start


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-j', type=int, default=4, help='worker processes (default 4)')
    a = p.parse_args()
    setup_worker()
    # One prepared Hermes home for all workers: a new home first sets up its own Python environment (~10 s).
    shared = tempfile.mkdtemp(prefix='ah-tests-hermes-')
    Path(shared, 'config.yaml').write_text('auth:\n  adopt_external_logins: false\n')
    if shutil.which('hermes'):
        subprocess.run(['hermes', 'kanban', 'boards', 'create', 'warmup'], capture_output=True, timeout=300,
                       env={**os.environ, 'HERMES_HOME': shared})
    os.environ['AGENT_ROSTER_TEST_HERMES_HOME'] = shared
    ids = sorted(test_ids(unittest.defaultTestLoader.discover(str(TESTS), top_level_dir=str(TESTS))),
                 key=lambda i: (not any('.%s.' % c in i for c in FIRST), i))
    # The long integration tests one by one; the quick ones together in one job (previews use fixed port ranges).
    jobs = [[i] for i in ids if any('.%s.' % c in i for c in SLOW)]
    jobs.insert(len(jobs) // 2, [i for i in ids if not any('.%s.' % c in i for c in SLOW)])
    start = time.time()
    failed, skipped = [], 0
    try:
        with multiprocessing.get_context('spawn').Pool(a.j, initializer=setup_worker) as pool:
            for job, ok, n_skipped, output, took in pool.imap_unordered(run_job, jobs):
                skipped += n_skipped
                if not ok:
                    failed += job if len(job) == 1 else ['quick tests']
                    print(output)
    finally:
        shutil.rmtree(shared, ignore_errors=True)
    print('%d tests (%d skipped) in %d processes, %.0f s: %s' % (
        len(ids), skipped, a.j, time.time() - start, 'FAILED: ' + ', '.join(failed) if failed else 'all passed'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
