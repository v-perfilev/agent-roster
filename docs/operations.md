# Operations

## Day to day

`systemctl --user status agent-roster-lanes`, `journalctl --user -u agent-roster-lanes -f`,
`hermes gateway status|restart`, `agent-roster status [--refresh]`. Update: `git pull && ./install.sh` (it also
reconfigures every team).

## If something does not work

| symptom | look at |
|---|---|
| the bot does not answer | `agent-roster doctor` (bot token, gateway); is your id in the bot's allowed users (`agent-roster bot NAME` again)? |
| the team never reports by itself | send the bot one message: until then it does not know your chat (`agent-roster status` says so) |
| cards stay `ready` | `agent-roster status`: lane runner running? CLIs cooling down? session paused (`/work resume`)? Claude below its reserve? |
| a card is `blocked` | its reason is in the Supervisor's report or `hermes kanban --board NAME show <card>`; run logs in `~/.agent-roster/runs/<card>/` |
| "not logged in" for a CLI | `agent-roster doctor` names it; log in again as that account (`claude` → `/login`, `codex login`, `agy`) |
| answers come from the backup Supervisor | Claude's quota is out (`/quota`); it switches back by itself; `/work backup off` forces it |
| a preview link does not open | WireGuard active on the device? `agent-roster doctor` checks the firewall and the address |
| a GPU machine refuses the key | add `~/.config/agent-roster/gpu/id_ed25519.pub` to the provider account, then `/gpu` |

Words used here: **Supervisor** — the team's lead agent you talk to (Claude); **worker** — one run of an agent CLI on
a **card** (a task on the team's Kanban board) in its own git worktree and branch `wt/<card>`; **lane runner** — the
service that runs the cards; **work session** — a goal with a time budget; **backup Supervisor** — another agent CLI
answering while Claude is out; **wake-up** — an event that gives the Supervisor a turn.

## Tests

`python3 -m unittest discover -s tests` — the quick tests (about 30 s, no model calls). `python3 tests/run_full.py`
— everything, including the integration tests against the real Hermes (Kanban, profiles) and the installed agent CLIs
(their flags and sandbox), in 4 processes (about 3 min, no model calls): run it before merging to main and after
updating Hermes or a CLI. The agent CLIs in the runner tests are fakes reproducing their real output formats and
errors.
