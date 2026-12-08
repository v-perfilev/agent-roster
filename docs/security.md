# Security

| | Writes outside its worktree | Credentials (`~/.ssh`, `~/.hermes`, CLI logins, …) | Push |
|---|---|---|---|
| Codex worker | denied | not readable | blocked |
| Claude Code worker | denied | not readable | blocked |
| Gemini worker | denied (`agy --sandbox`) | not readable | blocked |
| Backup Supervisor | read-only | not readable | only the authorized push |
| Supervisor | no terminal, no code execution | — | only `git_push` |

On Linux the workers also cannot reach the account's systemd and D-Bus sockets (`/run/user/<uid>`) or tmux/screen
sockets, which would otherwise run commands outside the sandbox, and cannot create privileged nested namespaces.

* Workers get no host secrets in their environment; their git rewrites every push URL to an invalid scheme, has no
  credential helper and no ssh transport, and the project's pre-push hook requires a one-time ticket. The runner's
  own git ignores hooks and fsmonitor and refuses re-pointed worktrees.
* **Push** is a one-time authorization of one operation: an owner message with an imperative push request names the
  branch ("push the changes to main"), or the Supervisor proposes the exact operation and the owner answers with a
  plain yes. Refusals, questions, quoted reports and worker output never authorize; no force pushes.
* **Previews**: setup, build and server run in the workers' Codex sandbox (nothing starts without it), on ports
  41000–41999 that a firewall unit admits only on loopback and the WireGuard interface, whatever address a server
  binds. The owner reaches them only over WireGuard (10.77.0.1 is dropped on every other interface, devices route
  nothing else through it) or Tailscale (`serve`, never `funnel`). Docker, when installed (`--docker`), is rootless:
  no root daemon, its socket unreachable from the sandboxes, compose files checked before they start.
* **Network**: workers and their browser may reach any host (there is no allow-list); the protection is that a worker
  sees only its worktree and no credentials, and cannot push. The browser broker opens any http(s) page, local or
  external; Chromium keeps its own sandbox.
* Workers can connect to services on the server's loopback (their dev servers, previews, the broker). Do not run
  unauthenticated local services on the server (e.g. `hermes dashboard`).
* Run everything under one dedicated account that holds only what the agents may use: the subscription logins and the
  deploy key for the project repositories (in `~/.ssh`, unreadable from the sandboxes). Run `agent-roster doctor --sandboxes` on
  every host; it must report `ok` for every CLI before real work.
