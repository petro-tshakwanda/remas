#!/usr/bin/env bash
# Run the whole REMAS stack WITHOUT Docker: two brokers, two Ryu instances and
# the agent replicas, each agent wrapped in a restart loop that mimics Docker's
# "restart: on-failure" policy.
#   scripts/run_native.sh            start (reads ./.env)
#   scripts/run_native.sh stop       stop everything
#   scripts/run_native.sh kill broker-a|broker-b|ryu-a|ryu-b     (E6 fault injection)
#   scripts/run_native.sh start-one broker-a|broker-b|ryu-a|ryu-b
# Requirements: mosquitto, a Python 3.9 venv with Ryu at $RYU_VENV (default /opt/ryu-venv, made by scripts/setup_native.sh),
# and the agent requirements installed for python3 (pip install -r requirements-agents.txt).
set -euo pipefail
cd "$(dirname "$0")/.."
RYU_VENV=${RYU_VENV:-/opt/ryu-venv}
LOGDIR=${LOGDIR:-logs}
PIDFILE=$LOGDIR/pids
mkdir -p "$LOGDIR"
[ -f .env ] && set -a && . ./.env && set +a
# host paths for secrets when the secure profile is on
if [ "${REMAS_SECURE:-0}" = "1" ]; then
  export REMAS_MQTT_PASSDIR=${REMAS_HOST_PASSDIR:-$PWD/secrets} REMAS_MQTT_CA=${REMAS_HOST_CA:-$PWD/secrets/ca.crt}
  CONF_A=secrets/native-a.conf; CONF_B=secrets/native-b.conf
  export REMAS_MQTT_HOSTS=${REMAS_MQTT_HOSTS:-127.0.0.1:8883,127.0.0.1:8884}
else
  CONF_A=docker/mosquitto.conf; CONF_B=docker/mosquitto-b.conf
  export REMAS_MQTT_HOSTS=${REMAS_MQTT_HOSTS:-127.0.0.1:1883,127.0.0.1:1884}
fi
export REMAS_RYU_REST=${REMAS_RYU_REST:-http://127.0.0.1:8080,http://127.0.0.1:8081}

port_up() { (echo > /dev/tcp/127.0.0.1/$1) 2>/dev/null; }

start_one() {
  case "$1" in
    broker-a) setsid mosquitto -c "$CONF_A" >> "$LOGDIR/mosquitto-a.log" 2>&1 & echo $! >> "$PIDFILE" ;;
    broker-b) setsid mosquitto -c "$CONF_B" >> "$LOGDIR/mosquitto-b.log" 2>&1 & echo $! >> "$PIDFILE" ;;
    ryu-a) REMAS_EMITTER_ID=ryu-a REMAS_MQTT_USER=${REMAS_EMITTER_USER:-} REMAS_MQTT_PASS=${REMAS_EMITTER_PASS:-} \
             setsid "$RYU_VENV/bin/ryu-manager" --observe-links --ofp-tcp-listen-port 6653 --wsapi-port 8080 \
             ryu.app.ofctl_rest controller/remas_emitter.py >> "$LOGDIR/ryu-a.log" 2>&1 & echo $! >> "$PIDFILE" ;;
    ryu-b) REMAS_EMITTER_ID=ryu-b REMAS_MQTT_USER=${REMAS_EMITTER_USER:-} REMAS_MQTT_PASS=${REMAS_EMITTER_PASS:-} \
             setsid "$RYU_VENV/bin/ryu-manager" --observe-links --ofp-tcp-listen-port 6654 --wsapi-port 8081 \
             ryu.app.ofctl_rest controller/remas_emitter.py >> "$LOGDIR/ryu-b.log" 2>&1 & echo $! >> "$PIDFILE" ;;
    *) echo "unknown component $1"; exit 1 ;;
  esac
}

kill_one() {
  case "$1" in
    broker-a) pkill -f "mosquitto -c $CONF_A" || true ;;
    broker-b) pkill -f "mosquitto -c $CONF_B" || true ;;
    ryu-a) pkill -f "ofp-tcp-listen-port 6653" || true ;;
    ryu-b) pkill -f "ofp-tcp-listen-port 6654" || true ;;
  esac
}

case "${1:-start}" in
  stop)
    pkill -f "remas.run" 2>/dev/null || true
    pkill -f "ryu-manager" 2>/dev/null || true
    pkill -f "mosquitto -c $CONF_A" 2>/dev/null || true
    pkill -f "mosquitto -c $CONF_B" 2>/dev/null || true
    for i in $(seq 1 20); do pgrep -f "ryu-manager|remas.run|mosquitto -c" >/dev/null || break; sleep 0.25; done
    rm -f "$PIDFILE"; echo "stopped"; exit 0 ;;
  kill) kill_one "$2"; exit 0 ;;
  start-one) start_one "$2"; exit 0 ;;
esac

: > "$PIDFILE"
pa=${REMAS_MQTT_HOSTS%%,*}; pa=${pa##*:}; pb=${REMAS_MQTT_HOSTS##*,}; pb=${pb##*:}
port_up "$pa" || start_one broker-a
port_up "$pb" || start_one broker-b
for i in $(seq 1 40); do port_up "$pa" && port_up "$pb" && break; sleep 0.25; done
port_up "$pa" || { echo "MQTT broker A did not start (see $LOGDIR/mosquitto-a.log)"; exit 1; }
start_one ryu-a
start_one ryu-b
sleep 2

start_agent() {  # role id
  setsid bash -c "while true; do python3 -m remas.run $1 --id $2 >> $LOGDIR/$2.log 2>&1; rc=\$?; \
    [ \$rc -eq 0 ] && break; echo \"[restart after exit \$rc]\" >> $LOGDIR/$2.log; sleep 0.5; done" &
  echo $! >> "$PIDFILE"
}
for r in topology routing resilience intent flowbuilder; do
  start_agent "$r" "$r-a"; start_agent "$r" "$r-b"
done
start_agent green green-a
start_agent green green-b
echo "REMAS running (logs in $LOGDIR/). Intent API: http://127.0.0.1:${REMAS_INTENT_HTTP:-8090}/explain"
