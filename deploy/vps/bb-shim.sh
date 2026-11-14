#!/bin/sh
# O núcleo chama "bb". Em uma máquina que não é o servidor, só o CLI de máquina
# autentica, e só pela porta local que o daemon abre com número novo a cada partida.
cli=/usr/local/lib/node_modules/bb-app/host-daemon/dist/bb
cache=/run/bb-proxy-port
listening() {
  awk 'NR > 1 && $4 == "0A" && $2 ~ /^0100007F:/ { split($2, a, ":"); print a[2] }' /proc/net/tcp |
    while read -r hex; do printf '%d\n' "0x$hex"; done
}
port=$(cat "$cache" 2>/dev/null || true)
if [ -z "$port" ] || ! listening | grep -qx "$port"; then
  port=
  for candidate in $(listening); do
    [ "$candidate" = "${BB_HOST_DAEMON_PORT:-38888}" ] && continue
    if BB_SERVER_URL="http://127.0.0.1:$candidate" "$cli" machine list --json >/dev/null 2>&1; then
      port=$candidate
      printf '%s\n' "$port" > "$cache"
      break
    fi
  done
fi
[ -n "$port" ] || { echo "bb: o daemon do BB não respondeu em nenhuma porta local" >&2; exit 1; }
BB_SERVER_URL="http://127.0.0.1:$port" exec "$cli" "$@"
