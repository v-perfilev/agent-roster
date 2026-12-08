"""Shared by the tests: which ones are part of the quick default run."""
import os
import unittest

# Integration tests against the real Hermes and the installed agent CLIs take minutes: they run in the full suite,
# `python3 tests/run_full.py` (in parallel), or with AGENT_ROSTER_FULL_TESTS=1.
slow = unittest.skipUnless(os.environ.get('AGENT_ROSTER_FULL_TESTS'),
                           'integration test: python3 tests/run_full.py')
