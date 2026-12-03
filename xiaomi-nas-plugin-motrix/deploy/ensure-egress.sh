#!/bin/sh
# This NAS runs Docker's default bridge without an outbound masquerade rule.
# Give only the Motrix container's current address outbound access.
set -eu

DOCKER=/data/docker/docker
CONTAINER=motrix-server
CHAIN=MOTRIX_EGRESS

attempt=0
while ! "$DOCKER" inspect --type container -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -qx true; do
  attempt=$((attempt + 1))
  if [ "$attempt" -ge 15 ]; then
    echo 'Motrix container did not start; outbound rule not installed' >&2
    exit 1
  fi
  sleep 2
done

# One inspect keeps the network mode and the address consistent.
read_address=$(cat <<'PY'
import ipaddress, json, sys

try:
    container, = json.load(sys.stdin)
    mode = container['HostConfig']['NetworkMode']
    networks = container['NetworkSettings']['Networks']
    address = networks[next(iter(networks))]['IPAddress']
except (ValueError, KeyError, TypeError, IndexError, StopIteration):
    raise SystemExit('cannot read the Motrix container network')
if mode not in ('default', 'bridge') or len(networks) != 1:
    raise SystemExit(f'unexpected Motrix network mode: {mode}')
try:
    ip = ipaddress.ip_address(address)
except ValueError:
    ip = None
if (not isinstance(ip, ipaddress.IPv4Address) or not ip.is_private
        or ip.is_unspecified or ip.is_loopback or ip.is_link_local):
    raise SystemExit('Motrix bridge address is not a private IPv4 address')
print(ip)
PY
)
ip="$("$DOCKER" inspect --type container "$CONTAINER" | python3 -c "$read_address")"

iptables -t nat -N "$CHAIN" 2>/dev/null || true
if ! iptables -t nat -C "$CHAIN" -s "$ip/32" ! -o docker0 -j MASQUERADE 2>/dev/null; then
  # Replace only this chain's previous address; shared chains are left alone.
  iptables -t nat -F "$CHAIN"
  iptables -t nat -A "$CHAIN" -s "$ip/32" ! -o docker0 -j MASQUERADE
fi
iptables -t nat -C POSTROUTING -j "$CHAIN" 2>/dev/null || iptables -t nat -A POSTROUTING -j "$CHAIN"
echo "Motrix outbound network ready for $ip"
