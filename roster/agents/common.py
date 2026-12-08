"""Helpers shared by the agent CLI drivers."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path


def read(path):
    try:
        return Path(path).read_text(errors='replace')
    except OSError:
        return ''


def last_json(out):
    """The CLI's final JSON object (the last line of its output), or {}."""
    try:
        data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
    except (ValueError, IndexError):
        return {}
    return data if isinstance(data, dict) else {}


def json_lines(out):
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict):
            yield ev


def not_json(out):
    """Output lines that are not JSON events (a crash, a plain-text error)."""
    return '\n'.join(l for l in out.splitlines() if not l.lstrip().startswith('{'))


def run(argv, timeout, env):
    """A short command (a usage report): its stdout, killed with its process group on timeout."""
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL,
                             start_new_session=True, env=env)
        try:
            p.wait(timeout=timeout)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, 9); p.wait()
        if p.returncode:
            raise ValueError('usage command failed')
        out.seek(0)
        return out.read(4 << 20).decode('utf-8', 'replace')


def bucket(name, remaining, reset):
    from ..quota import timestamp
    return {'bucket': name, 'remaining_percent': round(max(0.0, min(100.0, float(remaining))), 2), 'reset_at': timestamp(reset)}
