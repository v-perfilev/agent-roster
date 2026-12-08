#!/usr/bin/env bash
# Private access to agent-roster previews from the owner's devices, without accounts: a small WireGuard network.
#
#   sudo ./wireguard-setup.sh <public IP or hostname of this server> [udp port, default 51820]
#   sudo ./wireguard-setup.sh add <device name>          # one more device later (e.g. ipad)
#
# Creates interface wg-preview with the server at 10.77.0.1 and one key pair per device (mac, phone by default).
# Devices route ONLY 10.77.0.1 through the tunnel (their other traffic is untouched), cannot reach anything else
# through this server (no forwarding), and 10.77.0.1 is unreachable from any other interface. Prints a QR code for
# the phone (WireGuard app -> "+" -> scan) and writes the Mac's file (WireGuard app -> "Import tunnel from file").
# Then put {"preview_access": {"address": "10.77.0.1"}} into ~/.agent-roster/config.json of the agent-roster user.
# Idempotent: re-running keeps existing keys. Needs UDP <port> open in the provider's firewall.
set -euo pipefail
IF=wg-preview; NET=10.77.0; DIR=/etc/wireguard/agent-roster; CONF=/etc/wireguard/$IF.conf
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)"; exit 1; }
umask 077

install_tools() {
  command -v wg >/dev/null && command -v qrencode >/dev/null && command -v iptables >/dev/null && return
  apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq wireguard-tools qrencode iptables
}

listen_port() { sed 's/.*://' "$DIR/endpoint"; }

key() {  # key <name>: create once
  [ -s "$DIR/$1.key" ] || { wg genkey > "$DIR/$1.key"; }
  wg pubkey < "$DIR/$1.key" > "$DIR/$1.pub"
}

device_conf() {  # device_conf <name> <host number>
  local name=$1 n=$2
  key "$name"
  cat > "$DIR/$name.conf" <<EOF
[Interface]
PrivateKey = $(cat "$DIR/$name.key")
Address = $NET.$n/32

[Peer]
PublicKey = $(cat "$DIR/server.pub")
Endpoint = $(cat "$DIR/endpoint")
AllowedIPs = $NET.1/32
PersistentKeepalive = 25
EOF
  echo "$name $n" >> "$DIR/devices.new"
}

server_conf() {
  local name n
  {
    cat <<EOF
[Interface]
Address = $NET.1/24
ListenPort = $(listen_port)
PrivateKey = $(cat "$DIR/server.key")
# previews on $NET.1 only via the tunnel (accepted ahead of any host firewall such as ufw); peers reach only
# $NET.1; nothing is forwarded
# (the server itself may reach $NET.1 over lo: the harness checks its previews that way)
PostUp = iptables -I INPUT -d $NET.1 ! -i %i -j DROP; iptables -I INPUT -d $NET.1 -i lo -j ACCEPT; iptables -I INPUT -i %i ! -d $NET.1 -j DROP; iptables -I INPUT -i %i -d $NET.1 -p tcp --dport 41000:41899 -j ACCEPT; iptables -I FORWARD -i %i -j DROP; iptables -I FORWARD -o %i -j DROP
PostDown = iptables -D INPUT -d $NET.1 ! -i %i -j DROP; iptables -D INPUT -d $NET.1 -i lo -j ACCEPT; iptables -D INPUT -i %i ! -d $NET.1 -j DROP; iptables -D INPUT -i %i -d $NET.1 -p tcp --dport 41000:41899 -j ACCEPT; iptables -D FORWARD -i %i -j DROP; iptables -D FORWARD -o %i -j DROP
EOF
    while read -r name n; do
      printf '\n# %s\n[Peer]\nPublicKey = %s\nAllowedIPs = %s.%s/32\n' "$name" "$(cat "$DIR/$name.pub")" "$NET" "$n"
    done < "$DIR/devices"
  } > "$CONF"
}

show() {  # show <name>
  echo; echo "=== $1: $DIR/$1.conf"
  if [ "$1" = phone ] || [ "${2:-}" = qr ]; then qrencode -t ansiutf8 < "$DIR/$1.conf"; fi
}

apply() {
  server_conf
  if ip link show "$IF" >/dev/null 2>&1; then
    wg syncconf "$IF" <(wg-quick strip "$IF")
  elif [ -d /run/systemd/system ]; then
    systemctl enable --now "wg-quick@$IF" >/dev/null   # also brings it back after a reboot
  else
    wg-quick up "$IF" >/dev/null 2>&1                    # no systemd (container): up for this boot only
  fi
  if command -v ufw >/dev/null && ufw status | grep -q 'Status: active'; then
    ufw allow "$(listen_port)/udp" >/dev/null
  fi
}

install_tools
mkdir -p "$DIR"
if [ "${1:-}" = add ]; then
  name=${2:?device name}; [[ $name =~ ^[a-z0-9-]{1,20}$ ]] || { echo "device name: a-z 0-9 -"; exit 1; }
  [ -s "$DIR/endpoint" ] || { echo "run the initial setup first"; exit 1; }
  if grep -q "^$name " "$DIR/devices"; then echo "$name exists"; show "$name" qr; exit 0; fi
  n=$(( $(awk '{print $2}' "$DIR/devices" | sort -n | tail -1) + 1 ))
  [ "$n" -le 254 ] || { echo "no free address in $NET.0/24"; exit 1; }
  : > "$DIR/devices.new"; device_conf "$name" "$n"; cat "$DIR/devices.new" >> "$DIR/devices"; rm -f "$DIR/devices.new"
  apply; show "$name" qr; exit 0
fi

endpoint=${1:?usage: wireguard-setup.sh <public IP or hostname> [port]}; port=${2:-51820}
case $endpoint in *:*) [ "${endpoint#[}" != "$endpoint" ] || endpoint="[$endpoint]" ;; esac   # IPv6 in brackets
echo "$endpoint:$port" > "$DIR/endpoint"
key server
if [ ! -s "$DIR/devices" ]; then
  : > "$DIR/devices.new"; device_conf mac 2; device_conf phone 3; mv "$DIR/devices.new" "$DIR/devices"
else  # endpoint may have changed: rewrite device files with existing keys
  cp "$DIR/devices" "$DIR/devices.old"; : > "$DIR/devices.new"
  while read -r name n; do device_conf "$name" "$n"; done < "$DIR/devices.old"
  mv "$DIR/devices.new" "$DIR/devices"; rm -f "$DIR/devices.old"
fi
apply
while read -r name n; do show "$name"; done < "$DIR/devices"
cat <<EOF

WireGuard is up: $(wg show "$IF" listen-port >/dev/null && echo "interface $IF, $NET.1, udp $port").
Mac: the file is root-only. On the server:  sudo install -m 600 -o "\$USER" $DIR/mac.conf ~/mac.conf
  on the Mac:  scp <account>@<this server>:mac.conf .   then on the server:  rm ~/mac.conf
  WireGuard app -> Import tunnel from file -> Activate.
Phone: WireGuard app -> + -> Create from QR code (above) -> Activate.
agent-roster user: add  "preview_access": {"address": "$NET.1"}  to ~/.agent-roster/config.json.
Make sure UDP $port is open in the provider's firewall / security group.
EOF
