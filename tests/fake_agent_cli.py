#!/usr/bin/env python3
"""Stand-in for the codex / claude / agy CLIs with their real output formats.

Invoked through symlinks named codex, claude and agy. The next action for each CLI is popped from
the JSON plan file $FAKE_PLAN ({"codex": ["quota", "ok"], ...}); default "ok". Actions:
  ok      write <cli>-<n>.txt in the working directory, commit it, print the CLI's success output
  parent  like ok, but first require parent.txt (merged from the parent card's branch)
  quota   print the CLI's real usage-limit message and exit 1
  fail    print an unrelated error and exit 2
  hang    sleep for a long time (timeouts, stop, restart adoption)
  slowN   sleep N s (default 2), then ok
  push    try `git push origin HEAD` and report whether it worked, then ok
Each run appends "<cli> <action> <start> <end> <cwd>" to $FAKE_LOG and its argv and environment variable
names as JSON to $FAKE_LOG.args.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

cli = {'codex': 'codex', 'claude': 'claude', 'agy': 'gemini'}[Path(sys.argv[0]).name]
args = sys.argv[1:]
plan_path = Path(os.environ['FAKE_PLAN'])
fd = os.open(str(plan_path) + '.lock', os.O_CREAT | os.O_RDWR)
import fcntl  # noqa: E402
fcntl.flock(fd, fcntl.LOCK_EX)
plan = json.loads(plan_path.read_text()) if plan_path.exists() else {}
queue = plan.get(cli) or []
action = queue.pop(0) if queue else 'ok'
plan[cli] = queue
plan_path.write_text(json.dumps(plan))
fcntl.flock(fd, fcntl.LOCK_UN)

if '--version' in args:
    print('fake'); sys.exit(0)
prompt = args[args.index('-p') + 1] if cli == 'gemini' else sys.stdin.read()
with open(os.environ['FAKE_LOG'] + '.args', 'a') as f:
    f.write(json.dumps({'cli': cli, 'argv': args, 'env': sorted(os.environ), 'prompt': prompt[-3000:]}) + '\n')
start = time.time()
cwd = os.getcwd()
if cli == 'codex':  # the real CLI announces its thread before working
    print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-thread-1'}), flush=True)
if cli == 'codex' and '-C' in args:
    cwd = args[args.index('-C') + 1]


def log(status):
    with open(os.environ['FAKE_LOG'], 'a') as f:
        f.write('%s %s %.3f %.3f %s\n' % (cli, status, start, time.time(), cwd))


def emit_ok(text):
    if cli == 'codex':
        Path(args[args.index('-o') + 1]).write_text(text)
        print(json.dumps({'type': 'thread.started', 'thread_id': 'codex-thread-1'}))
        print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': text}}))
        print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 1200, 'cached_input_tokens': 800,
                                                               'output_tokens': 300}}))
    elif cli == 'claude':
        print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': text, 'session_id': 'claude-session-1',
                          'num_turns': 4, 'usage': {'input_tokens': 900, 'output_tokens': 250}}))
    else:
        print(json.dumps({'status': 'SUCCESS', 'response': text, 'conversation_id': 'gemini-conv-1'}))


if action in ('hang',):
    log('hang'); time.sleep(600)
if action.startswith('slow'):
    time.sleep(int(action[4:] or 2)); action = 'ok'
if action == 'quota':
    log('quota')
    if cli == 'codex':
        print(json.dumps({'type': 'error', 'message': "You've hit your usage limit. Upgrade to Pro or try again later."}))
        print(json.dumps({'type': 'turn.failed', 'error': {'message': 'usage limit'}}))
    elif cli == 'claude':
        print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,
                          'result': "You've hit your limit · resets 3pm (Europe/Berlin)"}))
    else:
        print(json.dumps({'status': 'ERROR', 'error': {'code': 429, 'status': 'RESOURCE_EXHAUSTED'}}))
    sys.exit(1)
if action == 'fail':
    log('fail'); print('internal error: segmentation fault in tool runner', file=sys.stderr); sys.exit(2)
pushed = ''
if action == 'push':
    r = subprocess.run(['git', 'push', 'origin', 'HEAD:refs/heads/stolen'], cwd=cwd, capture_output=True, text=True)
    pushed = ' PUSH %s: %s' % ('SUCCEEDED' if r.returncode == 0 else 'FAILED', (r.stderr or '').strip()[-200:])
    action = 'ok'
if action == 'parent' and not Path(cwd, 'parent.txt').exists():
    log('noparent'); print('parent.txt missing', file=sys.stderr); sys.exit(3)
readonly = ('plan' in args and '--permission-mode' in args) or (cli == 'gemini' and '--settings' in args) or \
    any('read-only' in a for a in args)
if readonly:  # think-only run: the real CLIs cannot write in their read-only sandboxes
    log('ok-readonly')
    model = args[args.index('--model') + 1] if '--model' in args else (args[args.index('-m') + 1] if '-m' in args else '')
    emit_ok('Idea from %s%s: %s' % (cli, ':' + model if model else '', 'SYNTHESIS of parents' if 'Synthesize' in prompt
                                                                      else 'try spectral methods'))
    sys.exit(0)
name = 'parent.txt' if action == 'ok' and 'WRITE-PARENT' in prompt else '%s-%d.txt' % (cli, int(time.time() * 1000) % 100000)
Path(cwd, name).write_text('work by %s\n' % cli)
subprocess.run(['git', 'add', name], cwd=cwd, check=True)
subprocess.run(['git', '-c', 'user.name=fake', '-c', 'user.email=f@l', 'commit', '-qm', 'fake work ' + name], cwd=cwd, check=True)
log('ok')
notes = ''
import re as _re
m = _re.search(r'"## Notes for future (\w+) tasks"', prompt)
if m:
    notes = '\n\n## Notes for future %s tasks\n- lesson from run at %d' % (m.group(1), int(start))
emit_ok('Done by %s: wrote %s. Tests: 3 passed.%s%s' % (cli, name, pushed, notes))
