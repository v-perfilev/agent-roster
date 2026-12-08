"""Subscription quota: read through the official CLIs only, shared by every team on the host.

* ``refresh()`` asks each configured agent CLI for its own usage report, without a
  model turn (how: its driver in roster/agents). The snapshot is one JSON file
  read by the lane runner and by every team's Hermes plugin.
* ``classify_failure()`` recognises usage-limit / capacity failures in a CLI's
  error output. The phrases come from the installed CLI binaries; a successful
  answer is never scanned.
"""
from __future__ import annotations

import json
import math
import os
import re
import time
from datetime import datetime
from pathlib import Path

from . import agents

HOME = Path(os.environ.get('AGENT_ROSTER_HOME', Path.home() / '.agent-roster'))
SNAPSHOT = HOME / 'quota.json'
STALE_SECONDS = 1800

QUOTA = re.compile(
    r"usage limit|hit your (?:usage )?limit|reached your [\w -]*limit|out of (?:extra )?usage|"
    r"(?:session|weekly|daily|\d+-hour|five-hour|plan|opus|sonnet|fable|model) limit (?:reached|exceeded)|"
    r"limit reached|rate[ _-]?limit|too many requests|\b429\b|quota|resource[ _]exhausted|"
    r"requires usage credits|credit balance is too low|exhausted your capacity", re.I)
CAPACITY = re.compile(r"overloaded|\b529\b|\b503\b|service (?:is )?(?:temporarily )?unavailable|high demand", re.I)


def clean_env(env=None):
    return agents.clean_env(env)


def classify_failure(text):
    """'quota' | 'capacity' | None for the error output of a FAILED CLI run."""
    if not text:
        return None
    if QUOTA.search(text):
        return 'quota'
    if CAPACITY.search(text):
        return 'capacity'
    return None


def timestamp(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        t = float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
        return t if math.isfinite(t) and t > 86400 else None
    except (ValueError, TypeError, OverflowError):
        return None


def fetch(provider, timeout=40):
    exe = agents.executable(provider)
    if not exe:
        raise ValueError('%s CLI not installed' % agents.get(provider).EXECUTABLE)
    return agents.get(provider).fetch_quota(exe, timeout, clean_env())


def load():
    try:
        return json.loads(SNAPSHOT.read_text())
    except (OSError, ValueError):
        return {}


def refresh(providers=None, fetcher=fetch):
    snap = load()
    for name in (agents.names() if providers is None else providers):
        try:
            snap[name] = {'observed_at': time.time(), 'buckets': fetcher(name)}
        except Exception as exc:  # keep the previous observation, record the error
            snap.setdefault(name, {})['error'] = '%s: %s' % (type(exc).__name__, exc)
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = SNAPSHOT.with_suffix('.tmp'); tmp.write_text(json.dumps(snap, indent=1)); os.replace(tmp, SNAPSHOT)
    return snap


def plan_wide(provider, bucket):
    """Buckets that stop the whole CLI (a model-scoped bucket limits only that model, which the CLI reports itself
    if a worker actually uses it)."""
    return agents.get(provider).plan_wide(bucket) if provider in agents.DRIVERS else True


def exhausted_until(provider, snap=None, now=None):
    """Reset time if a fresh observation shows an exhausted plan-wide bucket for this provider, else None."""
    now = time.time() if now is None else now
    entry = (snap if snap is not None else load()).get(provider) or {}
    if not entry.get('buckets') or now - entry.get('observed_at', 0) > STALE_SECONDS:
        return None
    resets = [b['reset_at'] or now + 1800 for b in entry['buckets'] if plan_wide(provider, b['bucket'])
              and b['remaining_percent'] <= 0 and (b['reset_at'] is None or b['reset_at'] > now)]
    return max(resets) if resets else None


def model_exhausted_until(provider, model, snap=None, now=None):
    """Reset time if a fresh observation shows the usage limit of this one model exhausted (a model-scoped bucket,
    e.g. Claude's 'weekly_scoped:fable' for 'fable' or 'claude-fable-5-2'), else None."""
    now = time.time() if now is None else now
    entry = (snap if snap is not None else load()).get(provider) or {}
    if not model or not entry.get('buckets') or now - entry.get('observed_at', 0) > STALE_SECONDS:
        return None
    name = model.lower()
    resets = [b['reset_at'] or now + 1800 for b in entry['buckets']
              if ':' in b['bucket'] and b['bucket'].split(':', 1)[1] and b['bucket'].split(':', 1)[1] in name
              and b['remaining_percent'] <= 0 and (b['reset_at'] is None or b['reset_at'] > now)]
    return max(resets) if resets else None


def below(provider, percent, snap=None, now=None):
    """True if a fresh observation shows a plan-wide bucket of this provider under `percent` remaining (the reserve
    kept for the Supervisor: workers stop using that CLI there, the Supervisor goes on)."""
    now = time.time() if now is None else now
    entry = (snap if snap is not None else load()).get(provider) or {}
    if not percent or not entry.get('buckets') or now - entry.get('observed_at', 0) > STALE_SECONDS:
        return False
    return any(plan_wide(provider, b['bucket']) and b['remaining_percent'] < percent and
               (b['reset_at'] is None or b['reset_at'] > now) for b in entry['buckets'])


def summary(snap=None, now=None):
    """One short line per provider for prompts and Telegram."""
    now = time.time() if now is None else now
    snap = load() if snap is None else snap
    lines = []
    for name in agents.names():
        e = snap.get(name) or {}
        if not e.get('buckets'):
            lines.append('%s: unknown%s' % (name, (' (' + e['error'][:60] + ')') if e.get('error') else ''))
            continue
        parts = []
        for b in e['buckets']:
            reset = datetime.fromtimestamp(b['reset_at']).strftime('%d.%m %H:%M') if b['reset_at'] else '?'
            parts.append('%s %.0f%% (reset %s)' % (b['bucket'], b['remaining_percent'], reset))
        lines.append('%s [%d min ago]: %s' % (name, int((now - e['observed_at']) / 60), '; '.join(parts)))
    return '\n'.join(lines)
