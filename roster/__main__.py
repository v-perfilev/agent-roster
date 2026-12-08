"""agent-roster {init NAME | reconfigure TEAM | bot TEAM | gpu TEAM [...] | status [--refresh] | doctor [--sandboxes]}"""
from __future__ import annotations

import argparse
import subprocess
import sys

from . import admin, doctor, gpu, lanes, probe


def main(argv=None):
    p = argparse.ArgumentParser(prog='agent-roster', description=__doc__)
    sub = p.add_subparsers(dest='cmd', required=True, metavar='{init,reconfigure,bot,gpu,status,doctor}')
    n = sub.add_parser('init', help='set up a project and its team as sibling folders (created when missing)')
    n.add_argument('name', nargs='?', help='project name, e.g. myproject')
    n.add_argument('--project-name'); n.add_argument('--project-path', help='default: ./NAME')
    n.add_argument('--agents-name', help='default: NAME-agents'); n.add_argument('--agents-path', help='default: next to the project')
    n.add_argument('--no-install', action='store_true', help='only create the folders, do not register with Hermes')
    b = sub.add_parser('bot', help="connect a team's Telegram bot (asks for the token)")
    b.add_argument('team'); b.add_argument('--owner', help='your numeric Telegram id')
    sub.add_parser('reconfigure', help="apply the team folder (team.json, SOUL.md, worker.md, roles/) after a change"
                   ).add_argument('team', help='team name, or its folder')
    sub.add_parser('lanes').add_argument('--once', action='store_true')   # the lane runner service (systemd)
    sub.add_parser('status', help='teams, work sessions, lane runner and subscription quota'
                   ).add_argument('--refresh', action='store_true', help='read the quota from the CLIs now')
    sub.add_parser('doctor', help='check that this host is ready (no model calls)').add_argument(
        '--sandboxes', action='store_true', help='also make each CLI try to leave its sandbox (one short model turn each)')
    g = sub.add_parser('gpu', help="a team's GPU machines: list | <ssh command> | add NAME <ssh command> | remove NAME")
    g.add_argument('team'); g.add_argument('spec', nargs=argparse.REMAINDER)
    a = p.parse_args(argv)
    if a.cmd in ('init', 'bot', 'reconfigure'):
        try:
            if a.cmd == 'init':
                name = a.name or a.project_name
                if not name:
                    p.error('init needs a project name, e.g. agent-roster init myproject')
                out = admin.init(name, a.project_path, a.agents_name, a.agents_path, not a.no_install)
                print('\n'.join(['Project %s, team %s:' % (out['project'], out['agents'])] +
                                ['  - ' + x for x in out['done']] + ['Next:'] + ['  ' + x for x in out['next']]))
            elif a.cmd == 'bot':
                print(admin.bot(a.team, a.owner))
            else:
                print(admin.reconfigure(a.team))
        except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
            print('agent-roster %s: %s' % (a.cmd, exc), file=sys.stderr); return 2
    elif a.cmd == 'doctor':
        return max(doctor.doctor(), probe.main() if a.sandboxes else 0)
    elif a.cmd == 'gpu':
        try:
            admin.team_registry(a.team)
        except ValueError as exc:
            print('agent-roster gpu: %s' % exc, file=sys.stderr); return 2
        print(gpu.command(a.team, ' '.join(a.spec)))
    elif a.cmd == 'lanes':
        return lanes.main(['--once'] if a.once else [])
    else:
        print(admin.status(a.refresh))
    return 0


if __name__ == '__main__':
    sys.exit(main())
