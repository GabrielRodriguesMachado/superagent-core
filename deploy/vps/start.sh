#!/bin/sh
# Partida do contêiner do Superagent na VPS: pareia a máquina do BB na primeira vez,
# sobe o daemon e depois o núcleo.
set -eu
install -D -m 755 /config/bb-shim.sh /opt/superagent/bin/bb
export PATH=/opt/superagent/bin:$PATH BB_HOST_DAEMON_PORT=38888
if [ ! -f "$BB_DATA_DIR/auth.json" ]; then
  if [ -z "${BB_BOOTSTRAP_B64:-}" ]; then
    echo "Máquina ainda não pareada e sem credencial de pareamento: aguardando."
    exec sleep infinity
  fi
  BB_BOOTSTRAP="$(printf %s "$BB_BOOTSTRAP_B64" | base64 -d)" \
    /usr/local/bin/bb machine enroll --bootstrap-env BB_BOOTSTRAP
fi
unset BB_BOOTSTRAP_B64
# O daemon não precisa dos segredos do núcleo.
env -u SUPERAGENT_GITHUB_TOKEN -u ANTHROPIC_API_KEY -u SUPERAGENT_WEBHOOK_SECRET -u SUPERAGENT_BB_SECRET \
  -u SUPERAGENT_MEMORY_READ_TOKEN -u SUPERAGENT_OAUTH_CLIENT_SECRET -u SUPERAGENT_LINEAR_API_KEY \
  bb-app host-daemon --supervise --host-daemon-port "$BB_HOST_DAEMON_PORT" --server-url "$BB_REMOTE_URL" &
tries=0
until bb machine list --json >/dev/null 2>&1; do
  tries=$((tries + 1))
  [ "$tries" -lt 60 ] || { echo "O daemon do BB não respondeu em 2 minutos." >&2; exit 1; }
  sleep 2
done
echo "Máquina do BB conectada."
[ "${SUPERAGENT_RUN:-0}" = 1 ] || exec sleep infinity
exec /app/.venv/bin/python -m superagent.cli run --config /data/config.toml --database /data/state.sqlite3 \
  --interval 60 --webhook-port 38990 --reconcile-interval 300 --backup-dir /backups
