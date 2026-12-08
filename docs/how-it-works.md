# How it works

```
Owner ─Telegram─▶ Hermes gateway ─▶ Supervisor (Claude via Claude Code; backup: Codex / Gemini CLI)
                                       │ Kanban cards: create / block / comment / unblock
                                       ▼
                        Hermes Kanban board per team ◀──── done / blocked (triaged wake-ups) ───┐
                                       ▼                                                        │
                 lane runner: claim → git worktree wt/<card> (+ parent branches merged)         │
                              → codex exec / claude -p / agy, each in its own sandbox ──────────┘
```

Hermes is the engine (bots, Supervisor agent, sessions and compression, Kanban, approvals). This repository adds
only what Hermes lacks:

| Component | Purpose |
|---|---|
| `roster/agents/` | One driver per agent CLI: its flags, output format, sandbox, usage report, login, backup mode and (for the Supervisor's) Hermes provider. Nothing else in the harness names a CLI; adding a CLI is adding a driver. |
| `roster/lanes.py` | Lane runner (one service per host): runs cards with the official CLIs as full agents in sandboxed worktrees; role model priorities; fallback across CLIs on usage limits and parking until quota resets; shared per-subscription concurrency across teams; stop/correct a running card; stateful roles resume their own conversation; survives restarts (adopts running workers); keeps a work session going until its goal or deadline; progress reports; browser broker; preview cleanup. |
| `roster/backup.py` | Backup Supervisor: while the Supervisor's model is unavailable, its turn runs on another agent CLI (read-only, structured output) with the same context; its actions run under the same rules. |
| `plugin/agent-roster` | Hermes plugin: tools `work_session`, `project_memory`, `quota_status`, `git_branch`, `git_push`, `preview`, `brainstorm`; owner-intent hooks (push), board pinning and card rules, wake-up triage (no model call for routine card events), outage detection and hand-over; `/work`, `/quota`. |
| `roster/state.py`, `quota.py` | Team state (session, roles, memory, journal, grants, push authorization); one quota view of the host's subscriptions from each CLI's zero-inference usage report. |
| `roster/preview.py` | Private previews of an exact commit (static files or a server command), sandboxed. |
| `roster/install.py`, `admin.py`, `gpu.py`, `doctor.py` | Team folder → Hermes profile, plugins, board, repository guard; `init`, `reconfigure`, `bot`, `status`, a team's GPU machines; host checks. |
| `roster/probe.py` | Sandbox verification on the host. |
| `remote/` | `gpujob.py` (GPU host jobs), `browser-broker.js` + `browser.py` (workers' browser), `wireguard-setup.sh`, `preview-firewall.sh`. |

**Fallback.** Workers: role priorities → team order, switching CLI on usage limits or failures, parking a card until
a subscription resets; a card is blocked for the Supervisor after `attempts` failures or `max_runs` runs. Supervisor:
Claude model chain inside Hermes (`supervisor.model` → `fallback_models`, with Hermes' own retries), then the backup
Supervisor (`supervisor.backup_order`), which also answers the message Claude failed on; you are told once per
outage. When Claude is back it is shown your messages and what the backup did.

**Brainstorms.** "Brainstorm how to speed up the solver: ten participants, different models" — the Supervisor's
`brainstorm` tool creates independent think-only participants (they read the project and search the web, change
nothing, no worktree), spread round-robin over models (`brainstorm.models` in the host config; any `<cli>` or
`<cli>:<model>`) and optional angles, plus a synthesis card (the Supervisor's model) that waits for all of them; the Supervisor is woken once, for the
synthesis. Participants do not see each other's answers. They run as many at a time as the host limits allow, with
the usual fallback on usage limits; a participant that cannot answer completes with the reason, so the synthesis never
stalls. Ten participants by default, at most 40 (the synthesis reads all answers at once); more than 20: the
Supervisor first shows the owner an estimate and waits for a yes. Any ordinary card can also pin a model
(`model="claude:sonnet"`).

**Memory and continuity.** `memory/PROJECT.md` in the team repository (Core, about 2000 characters, shown to the
Supervisor once per conversation and after each compaction, and to every worker; Decisions; Log; a rewrite keeps the
previous version as `PROJECT.md.bak`), Kanban (every task, report, branch, the model and tokens each run used), the
Hermes session, and the journal (`~/.agent-roster/teams/<team>/journal.jsonl`) that bridges Supervisor switches.
Nothing lives only in a provider session.

**Work sessions.** "You have nine hours": the Supervisor starts a session; the lane runner wakes it when the board is
idle, asks for progress reports and announces the deadline. When it waits on purpose (a GPU run of several hours) it
says so (`wait`) and is not nagged. At the deadline no new card starts; running ones stop shortly after, and 30 minutes
later the session finishes by itself. After a finish (`/work stop` too) running and queued cards are stopped.

**Notifications.** Card events reach the Supervisor as wake-ups, not Telegram messages; routine ones are handled
without a model call or answered `[SILENT]`; failures, the end of a chain, an idle board and deadlines get a turn.
Progress report every `notifications.progress_every_minutes`.
