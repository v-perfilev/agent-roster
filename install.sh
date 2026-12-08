#!/usr/bin/env bash
# agent-roster host installer (Ubuntu 22.04+/Debian 12+). Run as the dedicated, non-root account that will run the
# agents (e.g. `sudo adduser agent`, then log in as agent); it uses sudo only for system packages and services.
#
#   ./install.sh [--agents claude,codex,gemini] [--wireguard <public IP or hostname>] [--docker]
#
#   --agents      the agent CLIs you have subscriptions for (default: the ones configured already, else all three);
#                 claude is required: the Supervisor runs on it. Written to ~/.agent-roster/config.json "agents".
#   --wireguard   private network for previews: QR code for the phone, file for the Mac (remote/wireguard-setup.sh)
#   --docker      rootless Docker for this account (no root daemon): compose previews and the teams' services
#
# Idempotent: re-run it to update. Afterwards: log in to the CLIs once, then per project `agent-roster init NAME`,
# `agent-roster bot NAME`, optionally `agent-roster gpu NAME <ssh command>`; `agent-roster doctor`. See README.md.
set -euo pipefail

HERMES_REF=${HERMES_REF:-v0.23.6}                                         # tested Hermes Agent release
CLAUDE_PLUGIN_SHA=${CLAUDE_PLUGIN_SHA:-6620f7ca295d86cc622e9dc4d5817fd5a695297f}   # tested provider plugin
PLAYWRIGHT_VERSION=${PLAYWRIGHT_VERSION:-1.65.2}
NODE_MAJOR=22
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
ROSTER_HOME=${AGENT_ROSTER_HOME:-$HOME/.agent-roster}
BIN=$HOME/.local/bin
WIREGUARD=
AGENTS=
DOCKER=

while [ $# -gt 0 ]; do
  case $1 in
    --wireguard) WIREGUARD=${2:?--wireguard needs the server address}; shift ;;
    --agents) AGENTS=${2:?--agents needs a list, e.g. claude,codex}; shift ;;
    --docker) DOCKER=1 ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac; shift
done

# A host set up under the project's earlier name (agent-harness): move its state, GPU keys and services over. Running
# workers and previews keep running and are adopted by the new runner.
OLD=agent-harness
if [ -d "$HOME/.$OLD" ] && [ ! -e "$ROSTER_HOME" ]; then
  echo "Moving ~/.$OLD to $ROSTER_HOME (the project's earlier name)"
  systemctl --user disable --now "$OLD-lanes.service" >/dev/null 2>&1 || true
  rm -f "$HOME/.config/systemd/user/$OLD-lanes.service"
  mv "$HOME/.$OLD" "$ROSTER_HOME"
  for src in "$ROSTER_HOME"/previews/*/*/src; do   # preview checkouts are git worktrees of the projects
    [ -e "$src/.git" ] && git -C "$src" worktree repair >/dev/null 2>&1 || true
  done
fi
for f in "$ROSTER_HOME/config.json" "${HERMES_HOME:-$HOME/.hermes}"/profiles/*/distribution.yaml; do
  [ -f "$f" ] && grep -q "$HOME/.$OLD/" "$f" && sed -i "s|$HOME/.$OLD/|$ROSTER_HOME/|g" "$f"   # stored absolute paths
done
if [ -d "$HOME/.config/$OLD" ] && [ ! -e "$HOME/.config/agent-roster" ]; then
  mv "$HOME/.config/$OLD" "$HOME/.config/agent-roster"      # the GPU machines' key and ssh configs
fi
rm -f "$BIN/$OLD"
for link in "${HERMES_HOME:-$HOME/.hermes}"/plugins/$OLD "${HERMES_HOME:-$HOME/.hermes}"/profiles/*/plugins/$OLD; do
  [ -L "$link" ] && rm -f "$link"                                # the plugin is now plugin/agent-roster
done

if [ -z "$AGENTS" ]; then   # keep what this host has configured
  AGENTS=$(python3 -c 'import json,sys
try: a = json.load(open(sys.argv[1])).get("agents")
except Exception: a = None
print(",".join(a if isinstance(a, list) else (a or {})))' "$ROSTER_HOME/config.json" 2>/dev/null || true)
  AGENTS=${AGENTS:-claude,codex,gemini}
fi
for a in ${AGENTS//,/ }; do
  case $a in claude|codex|gemini) ;; *) echo "unknown agent '$a' (known: claude, codex, gemini)"; exit 2 ;; esac
done
agent() { case ",$AGENTS," in *",$1,"*) return 0 ;; esac; return 1; }
agent claude || { echo "--agents must include claude: the Supervisor runs on it"; exit 2; }

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
retry() { local n; for n in 1 2 3; do "$@" && return 0; echo "retrying ($n): $*"; sleep $((n * 10)); done; return 1; }
installer() {  # installer <url> [args]: an official install script, downloaded completely before it runs
  local f; f=$(mktemp); retry curl -fsSL --retry 3 "$1" -o "$f" && retry bash "$f" "${@:2}"; local rc=$?; rm -f "$f"; return $rc
}
have() { command -v "$1" >/dev/null 2>&1; }
[ "$(id -u)" != 0 ] || { echo "Run as the dedicated non-root account (e.g. 'agent'), not root."; exit 1; }
for g in docker lxd incus-admin libvirt disk; do   # each of these is root on the host, reachable by sandboxed agents
  if id -nG | grep -qw "$g"; then
    echo "This account is in the '$g' group, which is root-equivalent and reachable from the agents' sandboxes."
    echo "Remove it (sudo gpasswd -d $USER $g) or use a dedicated account."; exit 1
  fi
done
[ "$(uname -s)" = Linux ] && have apt-get || { echo "This installer supports Ubuntu/Debian hosts."; exit 1; }
sudo -n true 2>/dev/null || sudo -v   # asks for the password only when sudo needs one
for f in /etc/apparmor.d/$OLD-agy /etc/apparmor.d/$OLD-chromium; do   # the earlier name's profiles (same binaries)
  [ -f "$f" ] || continue
  sudo apparmor_parser -R "$f" >/dev/null 2>&1 || true; sudo rm -f "$f"
done
if [ -d "/etc/wireguard/$OLD" ] && [ ! -e /etc/wireguard/agent-roster ]; then
  sudo mv "/etc/wireguard/$OLD" /etc/wireguard/agent-roster        # the devices' keys: their tunnels keep working
fi
mkdir -p "$BIN" "$ROSTER_HOME"
LOGIN_PATH=$PATH                 # to tell the owner whether new shells will find agent-roster
export PATH="$BIN:$PATH"

say "System packages"
sudo apt-get update -qq
# socat: Claude Code's Linux sandbox needs it (without it Claude Code would run commands unsandboxed; the harness
# also makes it refuse to start then).
# xvfb: a virtual display for the workers' browser in headed mode (config.json browser.headed).
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl ca-certificates python3 bubblewrap socat ripgrep \
  fonts-noto-core fonts-dejavu-core xvfb >/dev/null
if ! have node || [ "$(node -p 'process.versions.node.split(".")[0]')" -lt 20 ]; then
  f=$(mktemp); retry curl -fsSL --retry 3 "https://deb.nodesource.com/setup_${NODE_MAJOR}.x" -o "$f"
  sudo -E bash "$f" >/dev/null; rm -f "$f"
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nodejs >/dev/null
fi

# Ubuntu 24.04+ confines unprivileged user namespaces (AppArmor). Allow them only for the programs that build sandboxes
# with them. bubblewrap (Claude Code and Codex worker sandboxes) follows Ubuntu's bwrap-userns-restrict: it may create
# the namespace, but everything it runs inside the sandbox has no capabilities (no nested root namespaces).
restricted() { [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)" = 1 ]; }
load_profile() {  # load_profile <name>  (profile text on stdin)
  have apparmor_parser || { echo "warning: user namespaces restricted but no apparmor_parser here ($1)"; cat >/dev/null; return 0; }
  sudo tee "/etc/apparmor.d/$1" >/dev/null && sudo apparmor_parser -r "/etc/apparmor.d/$1"
}
if restricted; then
  load_profile bwrap <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(attach_disconnected,mediate_deleted) {
  allow capability,
  allow file rwlkm /{**,},
  allow network,
  allow unix,
  allow ptrace,
  allow signal,
  allow mqueue,
  allow io_uring,
  allow userns,
  allow mount,
  allow umount,
  allow pivot_root,
  allow dbus,
  allow px /** -> bwrap//&unpriv_bwrap,
  include if exists <local/bwrap>
}

profile unpriv_bwrap flags=(attach_disconnected,mediate_deleted) {
  allow file rwlkm /{**,},
  allow network,
  allow unix,
  allow ptrace,
  allow signal,
  allow mqueue,
  allow io_uring,
  allow userns,
  allow mount,
  allow umount,
  allow pivot_root,
  allow dbus,
  allow pix /** -> &unpriv_bwrap,
  audit deny capability,
  include if exists <local/unpriv_bwrap>
}
EOF
fi
bwrap --unshare-user --ro-bind / / true || { echo "bubblewrap cannot create a sandbox on this host"; exit 1; }

say "Hermes Agent $HERMES_REF"
if ! have hermes || [ "$(cd "$HOME/.hermes/hermes-agent" 2>/dev/null && git describe --tags 2>/dev/null)" != "$HERMES_REF" ]; then
  installer https://hermes-agent.nousresearch.com/install.sh --branch "$HERMES_REF" --skip-setup
fi
retry hermes plugins install claude-subscription-directsdk --ref "$CLAUDE_PLUGIN_SHA" --yes-deps --force >/dev/null

say "Agent CLIs: $AGENTS (official installers; log in to each once, see the end)"
agent claude && { have claude || installer https://claude.ai/install.sh; }
# Into ~/.local/bin for this account, without touching npm's configuration (nvm users keep theirs).
agent codex && retry npm install -g --prefix "$HOME/.local" --silent @openai/codex >/dev/null
agent gemini && { have agy || installer https://antigravity.google/cli/install.sh; }
if agent gemini && restricted; then  # agy builds its own sandbox (not bwrap): the same rule as for bubblewrap above
  load_profile agent-roster-agy <<EOF
abi <abi/4.0>,
include <tunables/global>

profile agent-roster-agy $BIN/agy flags=(attach_disconnected,mediate_deleted) {
  allow capability,
  allow file rwlkm /{**,},
  allow network,
  allow unix,
  allow ptrace,
  allow signal,
  allow mqueue,
  allow io_uring,
  allow userns,
  allow mount,
  allow umount,
  allow pivot_root,
  allow dbus,
  allow ix $BIN/agy,
  allow px /** -> agent-roster-agy//&unpriv_agy,
  include if exists <local/agent-roster-agy>
}

profile unpriv_agy flags=(attach_disconnected,mediate_deleted) {
  allow file rwlkm /{**,},
  allow network,
  allow unix,
  allow ptrace,
  allow signal,
  allow mqueue,
  allow io_uring,
  allow userns,
  allow mount,
  allow umount,
  allow pivot_root,
  allow dbus,
  allow pix /** -> &unpriv_agy,
  audit deny capability,
}
EOF
fi

say "Browser for workers (headless Chromium, no display needed)"
mkdir -p "$ROSTER_HOME/tools"
(cd "$ROSTER_HOME/tools" && { [ -f package.json ] || echo '{"private": true}' > package.json; } &&
  retry npm install --silent --no-audit --no-fund "playwright@$PLAYWRIGHT_VERSION" >/dev/null &&
  retry npx --yes playwright install --with-deps chromium >/dev/null)
if restricted; then  # Chromium's own sandbox (the pages it opens are written by agents)
  load_profile agent-roster-chromium <<EOF
abi <abi/4.0>,
include <tunables/global>
profile agent-roster-chromium $HOME/.cache/ms-playwright/*/chrome-*/{chrome,chrome-headless-shell} flags=(unconfined) {
  userns,
  include if exists <local/agent-roster-chromium>
}
EOF
fi

if [ -n "$DOCKER" ]; then
  # Docker's own packages: the rootless tools are not in Ubuntu's docker.io. The root daemon is switched off; the
  # account runs its own daemon, whose socket (/run/user/<uid>) no worker sandbox can reach.
  say "Rootless Docker (compose previews, development services)"
  . /etc/os-release
  sudo install -m 0755 -d /etc/apt/keyrings
  retry sudo curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
  sudo chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$ID ${UBUNTU_CODENAME:-$VERSION_CODENAME} stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -qq
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq docker-ce docker-ce-cli containerd.io \
    docker-ce-rootless-extras docker-compose-plugin uidmap slirp4netns >/dev/null
  sudo systemctl disable --now docker.service docker.socket containerd.service >/dev/null 2>&1 || true
  sudo loginctl enable-linger "$USER"
  export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
  systemctl --user is-active -q docker.service || dockerd-rootless-setuptool.sh install >/dev/null
  systemctl --user enable --now docker.service >/dev/null 2>&1
  DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock docker info --format '{{.SecurityOptions}}' | grep -q rootless \
    || { echo "rootless Docker did not start"; exit 1; }
fi

if [ -n "$WIREGUARD" ]; then
  say "WireGuard for private previews"
  sudo "$REPO/remote/wireguard-setup.sh" "$WIREGUARD"
fi


say "Configuration"
python3 - "$ROSTER_HOME/config.json" "$WIREGUARD" "$AGENTS" "$DOCKER" <<'EOF'
import json, os, sys
path, wireguard, wanted, docker = sys.argv[1], sys.argv[2], sys.argv[3].split(','), sys.argv[4]
cfg = json.load(open(path)) if os.path.exists(path) else {}
old = cfg.get('agents')
if isinstance(old, dict):   # keep per-agent settings (limit, reserve_percent) of agents that stay
    cfg['agents'] = {a: old.get(a, {}) for a in wanted}
else:
    cfg['agents'] = wanted
# Brainstorm participants: the other agents and a lighter Claude model; the synthesis on the Supervisor's model.
# Recomputed when the agents change, unless the owner edited it.
auto = lambda names: {'models': [a for a in names if a != 'claude'] + ['claude:sonnet']}
if 'brainstorm' not in cfg or cfg['brainstorm'] == auto(list(old or [])):
    cfg['brainstorm'] = auto(wanted)
cfg.setdefault('browser', {'playwright_dir': os.path.join(os.path.dirname(path), 'tools'), 'channel': ''})
if wireguard:
    cfg['preview_access'] = {'address': '10.77.0.1'}
if docker:
    cfg['containers'] = {'docker_host': 'unix:///run/user/%d/docker.sock' % os.getuid()}
json.dump(cfg, open(path, 'w'), indent=1); print(path)
EOF
cat > "$BIN/agent-roster" <<EOF
#!/bin/sh
PYTHONPATH="$REPO\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m roster "\$@"
EOF
chmod +x "$BIN/agent-roster"

say "Preview port firewall (41000-41999 only on loopback and WireGuard)"
if [ -f "/etc/systemd/system/$OLD-firewall.service" ]; then   # the earlier name's unit: its rules go, the new ones follow
  sudo systemctl disable --now "$OLD-firewall.service" >/dev/null 2>&1 || true
  sudo rm -f "/etc/systemd/system/$OLD-firewall.service" "/usr/local/sbin/$OLD-preview-firewall"
fi
sudo install -o root -g root -m 755 "$REPO/remote/preview-firewall.sh" /usr/local/sbin/agent-roster-preview-firewall
sudo tee /etc/systemd/system/agent-roster-firewall.service >/dev/null <<'EOF'
[Unit]
Description=agent-roster preview port firewall
DefaultDependencies=no
After=local-fs.target ufw.service netfilter-persistent.service
Before=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/agent-roster-preview-firewall up
ExecStop=/usr/local/sbin/agent-roster-preview-firewall down

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable agent-roster-firewall.service >/dev/null 2>&1
sudo systemctl restart agent-roster-firewall.service

say "Services (start at boot, restart on failure)"
sudo loginctl enable-linger "$USER"
export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/agent-roster-lanes.service" <<EOF
[Unit]
Description=agent-roster lane runner (workers, watchdog, previews, browser)
After=network-online.target

[Service]
WorkingDirectory=$REPO
Environment=PATH=$BIN:/usr/local/bin:/usr/bin:/bin
Environment=PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 -m roster lanes
Restart=always
RestartSec=10
# Workers and previews keep running across a runner restart; the new runner adopts them.
KillMode=process

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable agent-roster-lanes.service >/dev/null 2>&1
systemctl --user restart agent-roster-lanes.service   # picks up updated code; running workers are adopted
if systemd-detect-virt -cq 2>/dev/null; then   # Hermes refuses user services inside containers
  sudo env "PATH=$PATH" "HOME=$HOME" "$(command -v hermes)" gateway install --system --run-as-user "$USER" --if-missing
  sudo env "PATH=$PATH" "HOME=$HOME" "$(command -v hermes)" gateway restart --system >/dev/null
else
  hermes gateway install --start-now --start-on-login --if-missing
  hermes gateway restart >/dev/null                 # picks up an updated plugin
fi

# Teams pick up the new code (protocol, plugin, config) right away.
for reg in "$ROSTER_HOME"/teams/*.json; do
  [ -e "$reg" ] || continue
  "$BIN/agent-roster" reconfigure "$(basename "$reg" .json)" || echo "warning: reconfigure $(basename "$reg" .json) failed"
done

say "Done"
case ":$LOGIN_PATH:" in *":$BIN:"*) ;; *)
  echo "Add $BIN to your PATH (then open a new shell):  echo 'export PATH=\"$BIN:\$PATH\"' >> ~/.profile" ;;
esac
cat <<EOF
Next:
 1. Log in once to each subscription:  $(agent claude && printf 'claude (then /login)  ')$(agent codex && printf 'codex login  ')$(agent gemini && printf 'agy')
 2. Per project (the folders go next to this repository, in $(dirname "$REPO")):
      agent-roster init NAME        NAME/ (cloned already, or created empty) and NAME-agents/ next to it
      agent-roster bot NAME         its Telegram bot (asks for the token); then write the bot one message
      agent-roster gpu NAME ssh -p PORT root@HOST     GPU machine(s), only if the project needs them
      edit NAME-agents/ (roles/, SOUL.md, worker.md, team.json), then: agent-roster reconfigure NAME
 3. agent-roster doctor --sandboxes   (everything green? each CLI also tries to leave its sandbox: one short
                                       model turn each; plain "agent-roster doctor" makes no model calls)
EOF
exit 0
