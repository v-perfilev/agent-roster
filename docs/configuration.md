# Configuration

## Host

`~/.agent-roster/config.json`, shared by all teams:

| key | default | meaning |
|---|---|---|
| `agents` | set by `--agents` | the agent CLIs of this host, e.g. `["claude", "codex", "gemini"]`; with settings: `{"claude": {"limit": 8}, "codex": {}}` |
| `agents.<cli>.limit` | `5` | at most this many of its workers at the same time, all teams together (a ceiling, not a target; `0` = no workers) |
| `agents.<cli>.reserve_percent` | `20` for the Supervisor's CLI, else `0` | workers stop using it when its plan has less left: the rest is for the Supervisors |
| `brainstorm.models`, `.synthesizer` | the other CLIs + `claude:sonnet`; the Supervisor's model | default brainstorm participants and synthesis |
| `quota_refresh_minutes` | `10` | how often the CLIs' usage reports are read |
| `preview_access` | set by `--wireguard` | the private address previews are served on |

## Team

`myproject-agents/team.json` (apply with `agent-roster reconfigure myproject`):

| key | default | meaning |
|---|---|---|
| `project` | `../myproject` | the project repository, relative to the team folder |
| `language.owner` / `.internal` | `en` / `en` | the language the Supervisor writes to you in / of cards, reports, memory, commits |
| `approval` | `autonomous` | `supervised`: no work starts before you approve the plan (in plain words; the Supervisor records it) |
| `supervisor.model`, `.fallback_models` | `opus`, `["sonnet"]` | the Supervisor's models, in order |
| `supervisor.backup_order` | the host's other agents | the backup Supervisor while the Supervisor's model is out |
| `supervisor.compress_at_tokens` | `150000` | the Supervisor's conversation is compacted from this size |
| `workers.order` | the host's agents, in their order | which CLI takes a card first (roles may override); leave it out to follow the host |
| `workers.models` | `{"claude": "opus"}` | model per CLI for workers (missing or `null` = the CLI's default) |
| `workers.effort` | `medium` | reasoning effort for workers: `low`, `medium`, `high`, `xhigh`, `max` (a role can set its own) |
| `workers.max_runtime_minutes` | `120` | one run of a card is stopped after this |
| `workers.attempts` / `.max_runs` | `2` / `8` | failures before a card is blocked / runs of any outcome before it is blocked |
| `session.idle_wake_minutes` | `5` | an idle board wakes the Supervisor after this (3 times, then the session pauses) |
| `session.deadline_grace_minutes` | `10` | running cards stop this long after the deadline |
| `session.auto_finish_minutes` | `30` | the session finishes by itself this long after the deadline |
| `notifications.progress_every_minutes` | `120` | progress reports during a work session |
| `notifications.card_events` | `silent` | `notify`: also Hermes' own Telegram message per finished card |
| `preview` | none | how to serve the project, see [Previews](#previews-and-the-workers-browser) |
| `services` | none | a compose file in the team folder with development services (e.g. a database), kept running; workers get their addresses |

## Roles

`roles/<name>.md` in the team repository: `description`, `models` (priority, e.g. `claude:fable,
claude:opus, codex:gpt-6.2-sol, gemini:gemini-4-neon-high`: the first available one is used; when one model's own limit
ends, e.g. Fable's weekly one, only that model rests and the role goes on with the next), `effort` (`low` … `max`; agy
model names may carry it), `session: stateful|stateless`, instructions. The exact model names: `agy models`, and
`/model` inside `codex`. Team `approval`: `autonomous` or `supervised` (cards only after
the owner approves the plan). A new team has developer, tester, critic; the library (`templates/roles`) adds
researcher, experimenter, designer — copy a file into the team's `roles/` (or write one) and reconfigure.

## Languages

`team.json` → `language`: the owner is addressed in `owner` (e.g. `de`); cards, reports, memory and
commits use `internal` (default `en`).

## Previews and the workers' browser

The Supervisor's `preview` tool serves an exact branch or commit from its own checkout and sends the link; later
agent work never changes what the owner is testing. How a project is served, in `team.json`:

```json
"preview": {"kind": "static", "root": "dist", "build": ["npm", "run", "build"]}
"preview": {"kind": "command", "setup": ["npm", "ci"], "command": ["npm", "run", "dev", "--", "--port", "{port}"]}
"preview": {"kind": "compose", "file": "compose.preview.yml"}
```

A `compose` preview (the app with its database, in containers) needs `install.sh --docker`; the file publishes the
app as `"127.0.0.1:${PREVIEW_PORT}:<container port>"`. Docker runs rootless as the account itself; its socket is out
of every worker's reach and only the harness starts containers. Each compose file is checked before it starts:
no bind mounts outside the checkout, no privileged mode, host namespaces, devices or capabilities, ports only on
127.0.0.1. Containers cannot reach the server's loopback services.

Development services of a team (`"services": "services.yml"` in `team.json`, the file in the team folder), e.g. a
Postgres for tests, are kept running by the lane runner (started again after a reboot or a change of the file);
workers are told the addresses and use them from their sandboxes.

`{port}` (also `$PORT`) is the preview's port. A full product with a database runs as a command too (e.g. SQLite or
an embedded server started by the dev script).

Temporary previews expire (`hours`); a permanent one (`hours=0`, e.g. the stable version) comes back at the same
commit and URL after a crash or reboot (retried with backoff if that fails).

Workers cannot start a browser inside their sandbox, so the lane runner keeps a headless Chromium broker on
127.0.0.1; a worker runs `python3 <this repository>/remote/browser.py URL --viewport 390x844 --out shot.png` and gets a
screenshot (which it opens to judge the layout), the page text, console errors and failed requests; clicks, typing
and key presses run in the order given, and a named session (`--session NAME`) keeps the same tab and its login for
the next requests (30 idle minutes). No display is needed.

For testing a product as users see it (e.g. in production), the broker can run a normal, non-headless Chromium on a
virtual display: `"browser": {..., "headed": true}` (Xvfb, installed by install.sh). Chromium keeps its own sandbox;
`"no_sandbox": true` turns it off and is meant only for hosts where it cannot work (doctor warns). The runner
restarts the broker, with everything it started, when these settings or its code change.
