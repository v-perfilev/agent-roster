"""Containers for previews and development services: rootless Docker of this account (install.sh --docker).

The Docker daemon runs as the account itself, without root, and its socket lives in /run/user/<uid>, which no worker
sandbox can reach. Only the harness starts and stops containers (previews of kind "compose", the team's services);
agents never talk to Docker. Compose files come from the agents' work, so they are checked before every start:
nothing that reaches the host (bind mounts outside the checkout, privileged mode, host namespaces, devices, ports
not bound to 127.0.0.1). Rootless Docker is the second wall: even a container that got around the check has no more
rights than the account, and no access to the host's loopback services (browser broker, Hermes).

A team's development services (e.g. a database for tests), in team.json:
  "services": "services.yml"            a compose file in the team folder, kept running by the lane runner;
                                        workers are told the addresses (127.0.0.1:<port>)
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

from . import quota
from .state import read_json, write_json


def docker_host(cfg=None):
    """The rootless daemon's socket, or None when this host has no rootless Docker."""
    cfg = (read_json(quota.HOME / 'config.json', {}) or {}) if cfg is None else cfg
    host = (cfg.get('containers') or {}).get('docker_host')
    if host:
        return host
    sock = '/run/user/%d/docker.sock' % os.getuid()
    return 'unix://' + sock if os.path.exists(sock) else None


def available(cfg=None):
    return bool(shutil.which('docker') and docker_host(cfg))


def env(base=None):
    """Environment for the docker CLI: the rootless daemon, never another one."""
    out = {k: v for k, v in (os.environ if base is None else base).items() if not k.startswith('DOCKER_')}
    out['DOCKER_HOST'] = docker_host() or 'unix:///nonexistent'
    return out


def compose(project, *args, cwd=None, extra_env=None, timeout=1800):
    return subprocess.run(['docker', 'compose', '-p', project, *args], cwd=cwd, env={**env(), **(extra_env or {})},
                          capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def running(project):
    r = compose(project, 'ps', '--status', 'running', '-q', timeout=60)
    return r.returncode == 0 and bool(r.stdout.strip())


def check_compose(src, file, extra_env=None):
    """Problems that make this compose file unsafe to start (empty list = allowed). `src` is the directory the
    compose file may use: the preview's checkout, or the team folder for services."""
    r = subprocess.run(['docker', 'compose', '-f', file, 'config', '--no-env-resolution', '--format', 'json'], cwd=src,
                       env={**env(), **(extra_env or {})}, capture_output=True, text=True, timeout=120,
                       stdin=subprocess.DEVNULL)
    if r.returncode:
        return ['docker compose config failed: %s' % r.stderr.strip()[:300]]
    return problems(json.loads(r.stdout), src)


def problems(cfg, src):
    found, src = [], os.path.realpath(src)
    inside = lambda path: os.path.realpath(path) == src or os.path.realpath(path).startswith(src + os.sep)
    for name, svc in (cfg.get('services') or {}).items():
        build = svc.get('build') or {}
        if build.get('context') and not inside(build['context']):
            found.append('%s: build context %s outside the project' % (name, build['context']))
        if str(build.get('network') or '').startswith('host'):
            found.append('%s: build network host is not allowed' % name)
        for item in svc.get('env_file') or []:
            path = item.get('path') if isinstance(item, dict) else item
            if path and not inside(path):
                found.append('%s: env_file %s outside the project' % (name, path))
        for key in ('privileged', 'devices', 'cap_add', 'security_opt', 'device_cgroup_rules', 'volumes_from',
                    'userns_mode', 'gpus'):
            if svc.get(key):
                found.append('%s: %s is not allowed' % (name, key))
        for key in ('network_mode', 'pid', 'ipc', 'uts', 'cgroup'):
            if str(svc.get(key) or '').startswith(('host', 'container:', 'service:')):
                found.append('%s: %s=%s is not allowed' % (name, key, svc[key]))
        hosts = svc.get('extra_hosts') or []
        if any('host-gateway' in str(h) for h in (hosts.values() if isinstance(hosts, dict) else hosts)):
            found.append('%s: extra_hosts host-gateway is not allowed' % name)
        for v in svc.get('volumes') or []:
            if v.get('type') == 'bind':
                if not inside(v.get('source', '')):
                    found.append('%s: bind mount of %s outside the project' % (name, v.get('source')))
            elif v.get('type') not in ('volume', 'tmpfs'):
                found.append('%s: %s mount is not allowed' % (name, v.get('type')))
        for port in svc.get('ports') or []:
            if port.get('host_ip') != '127.0.0.1':   # also unpublished ones: Docker would pick a port on 0.0.0.0
                found.append('%s: port %s must be bound to 127.0.0.1' % (name, port.get('published') or port.get('target')))
    for kind in ('secrets', 'configs'):
        for name, item in (cfg.get(kind) or {}).items():
            if (item or {}).get('file') and not inside(item['file']):
                found.append('%s %s: file %s outside the project' % (kind, name, item['file']))
            if (item or {}).get('environment'):
                found.append('%s %s: host environment is not allowed' % (kind, name))
    for name, vol in (cfg.get('volumes') or {}).items():
        opts = (vol or {}).get('driver_opts') or {}
        if opts.get('device') or opts.get('o'):
            found.append('volume %s: driver options are not allowed' % name)
    return found


# ---------------------------------------------------------------- the team's development services

def services_file(team):
    rel = team.get('services')
    return Path(team.get('team_dir', '.')) / rel if rel else None


def services_state(team):
    return quota.HOME / 'teams' / team['name'] / 'services.json'


def ensure_services(team):
    """Keep the team's services running (started again after a reboot or a change of the file). Returns what it did,
    or None. The addresses are remembered for the workers' instructions."""
    path = services_file(team)
    if not path or not path.is_file() or not available():
        return None
    project = '%s-services' % team['name']
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    state = read_json(services_state(team), {}) or {}
    if state.get('hash') == digest and running(project):
        return None
    found = check_compose(path.parent, path.name)
    if found:
        write_json(services_state(team), {'hash': digest, 'error': '; '.join(found)[:500], 'addresses': []})
        return 'refused: ' + '; '.join(found)[:300]
    r = compose(project, '-f', path.name, 'up', '-d', '--remove-orphans', cwd=path.parent)
    if r.returncode:
        write_json(services_state(team), {'hash': digest, 'error': r.stderr.strip()[-500:], 'addresses': []})
        return 'failed: ' + r.stderr.strip()[-300:]
    cfg = json.loads(compose(project, '-f', path.name, 'config', '--format', 'json', cwd=path.parent).stdout or '{}')
    addresses = ['%s: 127.0.0.1:%s (container port %s)' % (name, p.get('published'), p.get('target'))
                 for name, svc in sorted((cfg.get('services') or {}).items()) for p in svc.get('ports') or []]
    write_json(services_state(team), {'hash': digest, 'addresses': addresses})
    return 'started %s' % ', '.join(sorted(cfg.get('services') or {}))


def services_section(team):
    """The workers' instructions about the team's services ('' when there are none)."""
    state = read_json(services_state(team), {}) or {}
    if not team.get('services') or not state.get('addresses'):
        return ''
    return ('## Development services (kept running for the team; use them, do not start your own)\n' +
            '\n'.join('- ' + a for a in state['addresses']))
