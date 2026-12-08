# agent-roster

An agent harness for long-running software and research work with **Claude Code, Codex and Gemini (Antigravity)**,
orchestrated through [Hermes Agent](https://github.com/NousResearch/hermes-agent) and built on its Kanban board.
Each project gets its own team of agents with its own Telegram bot; you talk to it in plain language and it works
autonomously for hours.

It runs the official CLIs on the subscriptions you already have: no API keys, no extracted tokens, no extra billing.

## Features

- **Teams per project.** Independent teams, each with its own bot, board, memory and configuration in a git repository.
- **Roles as files.** A role is a Markdown file: instructions, a model chain (e.g. `claude:fable, claude:opus, codex`)
  and reasoning effort. Add a critic, a researcher or a designer by adding a file.
- **Supervisor and workers.** A Supervisor (Claude) plans and reviews; workers run cards on the Hermes Kanban board,
  each in its own git worktree and sandbox.
- **Autonomous sessions.** "Keep researching, you have nine hours": the team works until the goal or the deadline,
  reports progress and waits on long GPU runs without stopping.
- **Fallback across subscriptions.** When one model or CLI hits its usage limit, work moves to the next one; a backup
  Supervisor answers while Claude is out.
- **GPU machines, previews, a browser.** Detached GPU jobs over ssh, private previews of exact commits (over
  WireGuard), and a browser workers use to check pages.
- **Push only on request.** Workers cannot push; you authorize each push in the chat.

## Requirements

- Ubuntu 22.04+ or Debian 12+, a dedicated non-root account with sudo.
- A Claude subscription (the Supervisor runs on it). Codex and Antigravity are optional.
- A Telegram bot per team (@BotFather) and your Telegram id.

## Quick start

```sh
mkdir -p ~/projects && git clone <this repository> ~/projects/agent-roster && cd ~/projects/agent-roster
./install.sh --agents claude,codex,gemini     # the CLIs you have subscriptions for
claude                                        # /login; likewise `codex login`, `agy`
agent-roster init myproject                  # ~/projects/myproject and its team, ~/projects/myproject-agents
agent-roster bot myproject                   # connect its Telegram bot, then send the bot one message
agent-roster doctor --sandboxes              # everything should be green
```

Then write to the bot: *"Look at the project and propose a plan"*, *"Keep working on X, you have nine hours"*,
*"Push the changes to main"*.

## A team

```
~/projects/myproject-agents/
  team.json     models, fallback order, sessions, previews
  SOUL.md       the Supervisor's instructions and your priorities
  worker.md     conventions for every worker
  roles/        one file per role
  memory/       the project memory the team keeps
```

A role, `roles/critic.md`:

```markdown
---
description: Independent critical review of a change, result or claim.
models: gemini, claude:opus, codex
session: stateful
---
Look for correctness bugs, unverified claims, missing tests, weak experimental design and simpler alternatives.
Verify claims yourself (run tests, reproduce numbers) instead of trusting reports. ...
```

Edit the folder, then `agent-roster reconfigure myproject`.

## Documentation

- [Setup](docs/setup.md): install options, server layout, teams, GPU machines
- [Configuration](docs/configuration.md): host and team settings, roles, previews, the browser
- [How it works](docs/how-it-works.md): architecture, fallback, brainstorms, memory, work sessions
- [Security](docs/security.md): sandboxes, credentials, push authorization
- [Operations](docs/operations.md): day-to-day commands, troubleshooting, tests

## License

[The Unlicense](LICENSE): public domain.
