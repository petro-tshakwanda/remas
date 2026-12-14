#!/usr/bin/env bash
# Full experiment campaign of the paper (Ubuntu 22.04/24.04, kernel OVS datapath).
#   sudo -E scripts/run_all.sh                       # Docker stack (default)
#   sudo -E STACK=native scripts/run_all.sh          # without Docker (scripts/run_native.sh)
# Optional: SECURE=1 (TLS + per-role ACL bus, after scripts/make_mqtt_security.sh)
#           RUNS_E1=30 RUNS_E2=20 RUNS_E3=10 RUNS_E4=10 RUNS_E5=10 RUNS_E6=20 PAPER=../paper
#           ONLY="e1 e6"   run only these experiments;  SKIP_DONE=1  skip result folders that exist
set -euo pipefail
cd "$(dirname "$0")/.."
STACK=${STACK:-docker}
RUNS_E1=${RUNS_E1:-30}; RUNS_E2=${RUNS_E2:-20}; RUNS_E3=${RUNS_E3:-10}; RUNS_E4=${RUNS_E4:-10}
RUNS_E5=${RUNS_E5:-10}; RUNS_E6=${RUNS_E6:-20}
PAPER=${PAPER:-../paper}
XARGS=${XARGS:-}   # "--userspace" on hosts without the OVS kernel module (E3 and silent failures are then skipped)
ONLY=${ONLY:-"e1 e2 e3 e4 e5 e6"}
SKIP_DONE=${SKIP_DONE:-0}
mkdir -p results
USERSPACE=0; [[ "$XARGS" == *--userspace* ]] && USERSPACE=1

want() { [[ " $ONLY " == *" $1 "* ]]; }
done_already() { [ "$SKIP_DONE" = 1 ] && [ -e "$1" ]; }

stack() {  # KEY=VALUE ... : (re)start the control plane with these settings
  cp .env.example .env
  if [ -f .env.secure ] && [ "${SECURE:-0}" = 1 ]; then   # SECURE=1: TLS + ACL bus profile
    for k in $(grep -o '^[A-Z_]*=' .env.secure | tr -d '='); do sed -i "/^$k=/d" .env; done
    cat .env.secure >> .env
  fi
  for kv in "$@"; do
    if grep -q "^${kv%%=*}=" .env; then sed -i "s|^${kv%%=*}=.*|$kv|" .env; else echo "$kv" >> .env; fi
  done
  echo "== stack: $*"
  # NOTE: 'mn -c' also kills ryu-manager, so clean Mininet BEFORE (re)starting the stack
  mn -c >/dev/null 2>&1 || true
  if [ "$STACK" = docker ]; then
    docker compose up -d --force-recreate >/dev/null
  else
    scripts/run_native.sh stop >/dev/null || true
    scripts/run_native.sh >/dev/null
  fi
  for i in $(seq 1 90); do   # wait until every role has a live leader
    n=$(curl -s -m 2 http://127.0.0.1:8090/health | python3 -c \
      "import json,sys; d=json.load(sys.stdin); print(len({v['role'] for v in d.values() if v['leader'] and not v['dead']}))" 2>/dev/null || echo 0)
    [ "$n" -ge 6 ] && break; sleep 1
  done
  sleep 2
}

e1() {  # label extra-args...
  local lab=$1; shift
  done_already "results/e1/$lab" && return 0
  python3 experiments/e1_linkfail.py --label "$lab" --runs "$RUNS_E1" "$@" $XARGS
}
e2() { local lab=$1; shift; done_already "results/e2/$lab" && return 0
       python3 experiments/e2_agentfail.py --label "$lab" --runs "$RUNS_E2" "$@" $XARGS; }
e6() { local lab=$1; shift; done_already "results/e6/$lab" && return 0
       python3 experiments/e6_infra.py --label "$lab" --runs "$RUNS_E6" --stack "$STACK" "$@" $XARGS; }

if want e1; then
  # link and switch failures: REMAS (node-protecting bypasses) vs reactive restoration
  stack REMAS_PROTECTION=1 REMAS_PROTECTION_MODE=node REMAS_SOUTHBOUND=bulk
  e1 proactive
  e1 node_proactive --fail node
  if [ "$USERSPACE" = 0 ]; then          # silent (gray) failures need tc on the kernel datapath
    e1 gray_bfd   --fail gray --bfd --duration 20
    e1 gray_nobfd --fail gray       --duration 20
  fi
  stack REMAS_PROTECTION=0 REMAS_SOUTHBOUND=bulk
  e1 reactive
  e1 node_reactive --fail node
  stack REMAS_PROTECTION=0 REMAS_SOUTHBOUND=rest
  e1 reactive_rest
fi
if want e2; then
  stack REMAS_PROTECTION=1 REMAS_HA_MODE=warm
  e2 warm; e2 warm_lf --linkfail
  stack REMAS_PROTECTION=1 REMAS_HA_MODE=cold
  e2 cold; e2 cold_lf --linkfail
fi
if want e3 && [ "$USERSPACE" = 0 ]; then
  stack REMAS_PROTECTION=1 REMAS_QOS=1
  done_already results/e3/setup.json || python3 experiments/e3_qos.py --runs "$RUNS_E3"
fi
if want e4 || want e5; then
  stack REMAS_PROTECTION=1
  want e4 && { done_already results/e4/e4_rows.json || python3 experiments/e4_scale.py --runs "$RUNS_E4" $XARGS; }
  want e5 && { done_already results/e5/e5_rows.json || python3 experiments/e5_green.py --runs "$RUNS_E5" $XARGS; }
fi
if want e6; then
  stack REMAS_PROTECTION=1
  e6 broker    --target broker
  e6 broker_lf --target broker --linkfail
  e6 ryu_lf    --target ryu    --linkfail
fi

# functional security test of the TLS + ACL bus (only with the secure profile)
if [ "${SECURE:-0}" = 1 ]; then
  stack REMAS_PROTECTION=1
  python3 tests/test_security.py || echo "WARNING: security test failed (see output above)"
fi

# numbers, macros and figures for the manuscript
mkdir -p "$PAPER"
scripts/collect_env.sh >/dev/null || true
python3 analysis/model_eval.py --paper "$PAPER"
python3 tools/analyze.py --results results --paper "$PAPER"
echo "done: results/summary.json, $PAPER/results_macros.tex, $PAPER/model_macros.tex, $PAPER/figures/"
