# Setup

## Requirements

* A server with Ubuntu 22.04+ or Debian 12+ and a dedicated non-root account with sudo (no display needed).
* A **Claude** subscription (Pro or Max): the Supervisor runs on it through Claude Code (Hermes supports no other
  subscription for it). **Codex** (ChatGPT plan) and **Antigravity** (Google AI plan) are optional: they add workers
  and the backup Supervisor. Name the ones you have: `./install.sh --agents claude,codex` — nothing else in the
  harness assumes a particular set.
* One Telegram bot per team (from @BotFather) and your numeric Telegram id (@userinfobot).
* Optional: GPU machines reachable over ssh (Python 3 and rsync); WireGuard on your phone/Mac for private previews.

## Layout on the server

One folder with sibling repositories, none nested in another, in the home of one dedicated account (e.g. `agent`):

```
~/projects/
  agent-roster/      this repository, shared by all teams (any folder name works)
  myproject/          a project's code
  myproject-agents/   its team: team.json, SOUL.md, worker.md, roles/, memory/ — its own git repository
  webapp/             another project, independent of the first
  webapp-agents/      its team, with its own bot and configuration
```

`agent-roster` holds no project data; updating it (`git pull && ./install.sh`) leaves the teams untouched.

Runtime state lives in `~/.hermes` (Hermes: profiles, sessions, Kanban) and `~/.agent-roster` (quota, sessions,
journals, previews, browser).

## Install

On an Ubuntu 22.04+/Debian 12+ host, as the dedicated non-root account with sudo:

```sh
mkdir -p ~/projects && git clone <this repository> ~/projects/agent-roster && cd ~/projects/agent-roster
./install.sh [--agents claude,codex,gemini] [--wireguard <server public IP>] [--docker]
```
`--docker` adds rootless Docker for previews in containers and the teams' development services (below).

It installs (idempotent, re-run to update): system packages, Node.js, bubblewrap and headless Chromium with the
AppArmor rules Ubuntu 24.04 needs for their sandboxes (bubblewrap after Ubuntu's `bwrap-userns-restrict`: nothing
inside a sandbox gets capabilities), Hermes Agent (pinned release) and its official Claude subscription provider
plugin, the three CLIs from their official installers, optionally WireGuard for private previews; the
`agent-roster` command; a firewall unit that keeps preview ports off the network; and two services that start at
boot: the Hermes gateway and the lane runner. The account must not be in `docker`, `lxd`, `incus-admin`, `libvirt`
or `disk` (the installer refuses): each is root on the host.

Host hygiene for the agents' account: an inbound firewall (ufw or the provider's) allowing only ssh and UDP 51820;
no tmux/screen sessions and no `ssh -A` agent forwarding as that account; no unauthenticated services on loopback.
`agent-roster doctor` checks these.

Then log in once to each subscription: `claude` (then `/login`), `codex login`, `agy`. If `agent-roster` is not
found, add `~/.local/bin` to your PATH (the installer says so). Devices for previews (with `--wireguard`): phone —
WireGuard app → "+" → scan the QR code the installer printed; Mac — on the server `sudo install -m 600 -o "$USER"
/etc/wireguard/agent-roster/mac.conf ~/mac.conf`, on the Mac `scp agent@server:mac.conf .`, then `rm ~/mac.conf` on
the server; WireGuard app → "Import tunnel from file"; more devices: `sudo ~/projects/agent-roster/remote/wireguard-setup.sh add <name>`. UDP 51820 must be open.

## A project and its team

```sh
cd ~/projects
agent-roster init myproject         # myproject/ and myproject-agents/ (created if missing, used as is if present)
agent-roster bot myproject          # its Telegram bot: asks for the token (@BotFather) and your Telegram id;
                                     # then send the bot one message, so the team knows your chat
agent-roster gpu myproject ssh -p 2222 root@203.0.113.10   # only if the project needs GPU machines
agent-roster reconfigure myproject  # after editing myproject-agents/ (roles/, SOUL.md, worker.md, team.json)
agent-roster doctor --sandboxes     # everything green? (--sandboxes: each CLI tries to leave its sandbox)
agent-roster status                 # teams, sessions, boards, GPU machines, quota
```

`init` takes the long form too: `agent-roster init --project-name myproject --project-path ~/projects/myproject
--agents-name myproject-agents --agents-path ~/projects/myproject-agents`. A missing project folder becomes an empty git
repository; a missing team folder gets a minimal configuration (`team.json`, `SOUL.md`, `worker.md`, roles
developer, tester, critic), committed in its own repository; existing folders are never overwritten. Everything
project-specific lives in the team folder: edit it (roles are files in `roles/`; more to copy in
`templates/roles`), then `agent-roster reconfigure myproject`. On a new server, `agent-roster reconfigure
~/projects/myproject-agents` registers a team folder that already exists.

**GPU machines belong to a team**, none, one or several. Paste the provider's ssh command:
`agent-roster gpu myproject ssh -p 2222 root@203.0.113.10` (or `/gpu ssh -p 2222 root@203.0.113.10` in the team's chat)
adds or replaces the machine `gpu`; `add NAME ...` / `remove NAME` manage several (`remove` alone removes the only
one); `/gpu` lists and checks them. Each
change rewrites the team's ssh config, forgets the old host key (rented machines reuse addresses), installs or
updates `gpujob` there and records its GPUs. The team's workers get the machines in their instructions and the
Supervisor sees them; a team without machines never hears of GPUs. Add the agents' public key
(`~/.config/agent-roster/gpu/id_ed25519.pub`, shown when a machine rejects it) once to the provider account (most
GPU rental services have account-level SSH keys) and every new machine accepts it. A GPU machine needs only Python 3 and rsync.

**Two kinds of teams:**

| | research project (GPU, no web) | web application (no GPU) |
|---|---|---|
| roles (`roles/`) | + researcher, experimenter | + designer |
| GPU | `agent-roster gpu NAME ssh ...` | — |
| `team.json` | no `preview` | `"preview": {"kind": "command", "setup": [...], "command": [...]}` |
| bot | `agent-roster bot NAME` | `agent-roster bot NAME` |
