#!/usr/bin/env python3
"""gpujob: detached, idempotent GPU jobs on a shared compute host (stdlib only).

Agents call it over plain ssh from their own terminal, e.g.
    ssh gpu-lab .local/bin/gpujob submit exp1-seed1 --gpus 1 --cwd work/exp1 -- python train.py
    ssh gpu-lab .local/bin/gpujob status exp1-seed1
    ssh gpu-lab .local/bin/gpujob logs exp1-seed1 --tail 100

* A job runs in its own session, so it survives the ssh connection (and the
  caller) going away. Re-running `submit` with the same name and command is a
  no-op that reports the existing job, so a retried ssh call never starts a
  duplicate. The same name with a different command is refused.
* GPUs are leased with one flock per device, held by the job's runner, and a
  device that nvidia-smi reports busy (another user, or an orphaned process)
  is never handed out. Jobs wait in `queued` until enough devices are free.
* `cancel` stops the whole process group; `--max-hours` is a hard deadline.
* A host reboot loses running jobs: they are reported as `lost`, never as
  finished.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get('GPUJOB_ROOT', Path.home() / '.gpujob'))
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')
TERMINAL = {'exited', 'failed', 'cancelled', 'timed_out', 'lost', 'rejected'}
BUSY_MIB = int(os.environ.get('GPUJOB_BUSY_MIB', '256'))  # an idle card shows ~1 MiB; a small CUDA job ~1 GiB


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%S%z')


def write_json(path, data):
    tmp = path.with_name('.' + path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=2) + '\n')
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def job_dir(name):
    if not NAME.fullmatch(name or ''):
        raise SystemExit('gpujob: invalid job name (letters, digits, . _ -; max 100)')
    return ROOT / 'jobs' / name


def devices():
    """Configured device ids, else the ones nvidia-smi lists, else none."""
    cfg = read_json(ROOT / 'config.json', {}) or {}
    if cfg.get('devices') is not None:
        return [str(d) for d in cfg['devices']]
    if shutil.which('nvidia-smi'):
        out = subprocess.run(['nvidia-smi', '--query-gpu=index', '--format=csv,noheader'],
                             capture_output=True, text=True, timeout=20)
        return [x.strip() for x in out.stdout.splitlines() if x.strip()]
    return []


def models():
    """Model and memory of each card, e.g. {"0": "<model>, <memory> MiB"}."""
    if not shutil.which('nvidia-smi'):
        return {}
    out = subprocess.run(['nvidia-smi', '--query-gpu=index,name,memory.total', '--format=csv,noheader'],
                         capture_output=True, text=True, timeout=20)
    return {i.strip(): ', '.join(x.strip() for x in rest) for i, *rest in
            (line.split(',') for line in out.stdout.splitlines() if line.strip())}


def busy_devices():
    """Devices with significant memory in use, whoever owns the process."""
    fake = os.environ.get('GPUJOB_FAKE_BUSY')
    if fake is not None:
        return set(x for x in fake.split(',') if x)
    if not shutil.which('nvidia-smi'):
        return set()
    out = subprocess.run(['nvidia-smi', '--query-gpu=index,memory.used', '--format=csv,noheader,nounits'],
                         capture_output=True, text=True, timeout=20)
    busy = set()
    for line in out.stdout.splitlines():
        try:
            idx, used = [x.strip() for x in line.split(',')]
            if int(float(used)) >= BUSY_MIB:
                busy.add(idx)
        except ValueError:
            continue
    return busy


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def group_alive(pgid):
    if not pgid:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        # macOS answers EPERM for a group that holds only zombies.
        return False


def status(name):
    d = job_dir(name)
    s = read_json(d / 'status.json')
    if s is None:
        return {'name': name, 'status': 'not_found'}
    if s['status'] not in TERMINAL and not alive(s.get('runner_pid')):
        # Runner gone without writing a terminal state: reboot, OOM kill, kill -9.
        if group_alive(s.get('pgid')):
            s['status'] = 'running'
            s['note'] = 'runner died; job process group still alive (devices may be unprotected)'
        else:
            s.update(status='lost', finished_at=s.get('finished_at') or now(),
                     note='runner and job vanished without an exit status (host reboot or kill)')
            write_json(d / 'status.json', s)
    return s


def cmd_submit(a):
    if not a.command:
        raise SystemExit('gpujob: missing command after --')
    d = job_dir(a.name)
    spec = {'command': a.command, 'gpus': a.gpus, 'cwd': str(Path(a.cwd).expanduser().resolve()),
            'max_hours': a.max_hours, 'env': dict(x.split('=', 1) for x in a.env)}
    (ROOT / 'jobs').mkdir(parents=True, exist_ok=True)
    with open(ROOT / '.submit.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if d.exists():
            old = read_json(d / 'spec.json')
            if old != spec:
                raise SystemExit('gpujob: job %s exists with a different spec; choose a new name' % a.name)
            return status(a.name)
        if not Path(spec['cwd']).is_dir():
            raise SystemExit('gpujob: working directory does not exist: ' + spec['cwd'])
        if a.gpus > len(devices()):
            raise SystemExit('gpujob: %d GPUs requested, %d configured' % (a.gpus, len(devices())))
        d.mkdir()
        write_json(d / 'spec.json', spec)
        write_json(d / 'status.json', {'name': a.name, 'status': 'queued', 'submitted_at': now(), 'gpus': a.gpus})
        runner = subprocess.Popen([sys.executable, os.path.abspath(__file__), '_run', a.name],
                                  stdin=subprocess.DEVNULL, stdout=open(d / 'runner.log', 'ab'),
                                  stderr=subprocess.STDOUT, start_new_session=True, close_fds=True,
                                  env={**os.environ, 'GPUJOB_ROOT': str(ROOT)})
        s = read_json(d / 'status.json'); s['runner_pid'] = runner.pid; write_json(d / 'status.json', s)
    return status(a.name)


def acquire(n, stop):
    """Hold flocks on n free devices; returns (ids, fds) or None if stopped."""
    leases = ROOT / 'leases'; leases.mkdir(exist_ok=True)
    while not stop():
        held = []
        busy = busy_devices()
        for dev in devices():
            if len(held) == n:
                break
            if dev in busy:
                continue
            fd = os.open(leases / ('gpu-%s.lock' % dev), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held.append((dev, fd))
            except BlockingIOError:
                os.close(fd)
        if len(held) == n:
            return [x[0] for x in held], [x[1] for x in held]
        for _, fd in held:
            os.close(fd)
        time.sleep(float(os.environ.get('GPUJOB_POLL', '5')))
    return None


def cmd_run(name):
    d = job_dir(name); spec = read_json(d / 'spec.json')
    s = read_json(d / 'status.json'); s['runner_pid'] = os.getpid(); write_json(d / 'status.json', s)
    stop_requested = [False]
    signal.signal(signal.SIGTERM, lambda *_: stop_requested.__setitem__(0, True))
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    cancelled = lambda: stop_requested[0] or (d / 'cancel').exists()
    got = acquire(spec['gpus'], cancelled) if spec['gpus'] else ([], [])
    if got is None:
        s.update(status='cancelled', finished_at=now()); write_json(d / 'status.json', s); return
    ids, fds = got
    env = {**os.environ, **spec['env'], 'CUDA_VISIBLE_DEVICES': ','.join(ids)}
    env.pop('GPUJOB_ROOT', None)
    try:
        with open(d / 'stdout.log', 'ab') as out, open(d / 'stderr.log', 'ab') as err:
            proc = subprocess.Popen(spec['command'], cwd=spec['cwd'], env=env, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=err, start_new_session=True)
    except OSError as exc:
        s.update(status='failed', error=str(exc), finished_at=now()); write_json(d / 'status.json', s); return
    s.update(status='running', started_at=now(), devices=ids, pid=proc.pid, pgid=proc.pid)
    write_json(d / 'status.json', s)
    deadline = time.monotonic() + spec['max_hours'] * 3600 if spec['max_hours'] else None
    final = None
    while proc.poll() is None:
        if cancelled():
            final = 'cancelled'
        elif deadline and time.monotonic() >= deadline:
            final = 'timed_out'
        if final:
            kill_group(proc.pid, proc=proc)
            break
        time.sleep(0.5)
    code = proc.wait()
    kill_group(proc.pid, grace=2)  # descendants left in the group
    s.update(status=final or ('exited' if code == 0 else 'failed'), exit_code=code, finished_at=now())
    write_json(d / 'status.json', s)
    for fd in fds:
        os.close(fd)


def kill_group(pgid, grace=10, proc=None):
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return
        until = time.monotonic() + grace
        while time.monotonic() < until:
            if proc is not None:
                proc.poll()  # reap the leader so it does not linger as a zombie
            if not group_alive(pgid):
                return
            time.sleep(0.2)


def cmd_cancel(name):
    d = job_dir(name); s = status(name)
    if s['status'] == 'not_found':
        return s
    (d / 'cancel').touch()
    if s['status'] not in TERMINAL:
        if not alive(s.get('runner_pid')) and s.get('pgid'):
            kill_group(s['pgid'])  # orphaned job: stop it directly
            s.update(status='cancelled', finished_at=now()); write_json(d / 'status.json', s)
        else:
            for _ in range(150):
                if status(name)['status'] in TERMINAL:
                    break
                time.sleep(0.2)
    return status(name)


def tail(path, lines):
    if not path.is_file():
        return ''
    with path.open('rb') as f:
        f.seek(0, 2); size = f.tell(); f.seek(max(0, size - 256 * 1024))
        return b'\n'.join(f.read().splitlines()[-lines:]).decode('utf-8', 'replace')


def main(argv=None):
    p = argparse.ArgumentParser(prog='gpujob', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='action', required=True)
    s = sub.add_parser('submit'); s.add_argument('name'); s.add_argument('--gpus', type=int, default=1)
    s.add_argument('--cwd', default='.'); s.add_argument('--max-hours', type=float, default=24)
    s.add_argument('--env', action='append', default=[], metavar='KEY=VALUE')
    for n in ('status', 'cancel'):
        sub.add_parser(n).add_argument('name')
    lg = sub.add_parser('logs'); lg.add_argument('name'); lg.add_argument('--tail', type=int, default=80); lg.add_argument('--stderr', action='store_true')
    sub.add_parser('list'); sub.add_parser('gpus')
    sub.add_parser('_run').add_argument('name')
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if argv[:1] == ['submit']:
        if '--' not in argv:
            raise SystemExit('gpujob: usage: gpujob submit NAME [options] -- COMMAND...')
        i = argv.index('--'); argv, command = argv[:i], argv[i + 1:]
    a = p.parse_args(argv); a.command = command
    if a.action == 'submit':
        if a.gpus < 0 or any('=' not in x for x in a.env):
            raise SystemExit('gpujob: invalid --gpus or --env')
        out = cmd_submit(a)
    elif a.action == '_run':
        return cmd_run(a.name)
    elif a.action == 'status':
        out = status(a.name)
    elif a.action == 'cancel':
        out = cmd_cancel(a.name)
    elif a.action == 'logs':
        job_dir(a.name)
        print(tail(job_dir(a.name) / ('stderr.log' if a.stderr else 'stdout.log'), a.tail)); return
    elif a.action == 'gpus':
        out = {'devices': devices(), 'busy': sorted(busy_devices()), 'models': models()}
    else:
        base = ROOT / 'jobs'
        out = [status(x.name) for x in sorted(base.iterdir())] if base.is_dir() else []
        out = [{k: j.get(k) for k in ('name', 'status', 'devices', 'submitted_at', 'finished_at', 'exit_code')} for j in out]
    print(json.dumps(out, indent=2))


if __name__ == '__main__':
    sys.exit(main())
