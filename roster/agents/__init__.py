"""Agent CLIs. Everything that knows one particular CLI lives in its driver module here (flags, output format,
sandbox, usage report, login, backup mode, Hermes provider); the rest of the harness works with the agents this host
configures in ~/.agent-roster/config.json:

  "agents": ["claude", "codex", "gemini"]                   the CLIs you have subscriptions for
  "agents": {"claude": {}, "codex": {"limit": 8}}            with settings

Per agent: `limit` — at most this many of its worker runs at the same time on this host, all teams together
(default 5; 0 = not used for workers); `reserve_percent` — workers stop using it when its plan has less left, so the
Supervisor keeps working (default 20 for the agent the Supervisor runs on, 0 for the others). Without "agents":
every known CLI that is installed.
"""
from __future__ import annotations

import json
import os
import shutil

from . import agy, claude, codex

DRIVERS = {d.NAME: d for d in (claude, codex, agy)}
DEFAULT_LIMIT = 5
SUPERVISOR_RESERVE = 20


def host_config():
    from .. import quota
    try:
        return json.loads((quota.HOME / 'config.json').read_text()) or {}
    except (OSError, ValueError):
        return {}


def _raw(cfg):
    raw = cfg.get('agents')
    if raw is None:
        return {n: {} for n, d in DRIVERS.items() if shutil.which(d.EXECUTABLE)}
    if isinstance(raw, list):
        return {str(n): {} for n in raw}
    return {str(n): (s or {}) for n, s in raw.items()}


def configured(cfg=None):
    """{name: {'limit', 'reserve_percent'}} for the configured agents this harness has a driver for, in order."""
    cfg = host_config() if cfg is None else cfg
    out = {}
    for name, s in _raw(cfg).items():
        if name in DRIVERS:
            out[name] = {'limit': int(s.get('limit', DEFAULT_LIMIT)),
                         'reserve_percent': float(s.get('reserve_percent',
                                                        SUPERVISOR_RESERVE if DRIVERS[name].HERMES_PROVIDER else 0))}
    return out


def unknown(cfg=None):
    """Configured names without a driver (typos)."""
    return [n for n in _raw(host_config() if cfg is None else cfg) if n not in DRIVERS]


def names(cfg=None):
    """Agents available for workers (configured, limit above 0), in the configured order."""
    return [n for n, s in configured(cfg).items() if s['limit'] > 0]


def get(name):
    return DRIVERS[name]


def executable(name):
    d = DRIVERS.get(name)
    return shutil.which(d.EXECUTABLE) if d else None


def supervisor(cfg=None):
    """The configured agent the Supervisor runs on (one with a Hermes provider), or None."""
    return next((n for n in configured(cfg) if DRIVERS[n].HERMES_PROVIDER), None)


def supervisor_capable():
    return [n for n, d in DRIVERS.items() if d.HERMES_PROVIDER]


def backups(cfg=None):
    """Agents that can take the Supervisor's turn while its own agent is out: the configured others."""
    sup = supervisor(cfg)
    return [n for n in configured(cfg) if n != sup and hasattr(DRIVERS[n], 'backup_command')]


def sandbox_runner(cfg=None):
    """(name, executable) of a configured agent whose sandbox can run any command (previews), or (None, None)."""
    for n in configured(cfg):
        if hasattr(DRIVERS[n], 'sandbox_command') and executable(n):
            return n, executable(n)
    return None, None


def model_agent(value):
    """The agent a bare model name belongs to ("sonnet"), or None."""
    return next((n for n, d in DRIVERS.items() if d.MODELS.search(value or '')), None)


def config_paths():
    """Every known CLI's login and config directories: no worker may read them."""
    return [p for d in DRIVERS.values() for p in d.CONFIG_PATHS]


def clean_env(env=None):
    """Never let an API key silently turn a subscription CLI into a paid API client."""
    env = dict(os.environ if env is None else env)
    for d in DRIVERS.values():
        for key in d.FORBIDDEN_ENV:
            env.pop(key, None)
    return env
