#!/bin/sh
# Preview and broker ports (41000-41999) answer only on loopback and the WireGuard interface, whatever address a
# preview server binds (e.g. `vite --host`). Installed by install.sh as a root-owned copy run by a boot-time unit.
#   preview-firewall up | down
set -e
PORTS=41000:41999; CHAIN=AR_PREVIEW
for ipt in iptables ip6tables; do
  command -v "$ipt" >/dev/null 2>&1 || continue
  case ${1:-up} in
    up)
      "$ipt" -N "$CHAIN" 2>/dev/null || "$ipt" -F "$CHAIN"
      "$ipt" -A "$CHAIN" -i lo -j ACCEPT
      "$ipt" -A "$CHAIN" -i wg-preview -j ACCEPT
      "$ipt" -A "$CHAIN" -j DROP
      "$ipt" -C INPUT -p tcp --dport "$PORTS" -j "$CHAIN" 2>/dev/null || "$ipt" -I INPUT 1 -p tcp --dport "$PORTS" -j "$CHAIN"
      ;;
    down)
      while "$ipt" -D INPUT -p tcp --dport "$PORTS" -j "$CHAIN" 2>/dev/null; do :; done
      "$ipt" -F "$CHAIN" 2>/dev/null || true
      "$ipt" -X "$CHAIN" 2>/dev/null || true
      ;;
    *) echo "usage: $0 up|down"; exit 2 ;;
  esac
done
