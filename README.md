# REMAS — REsilient Multi-Agent microServices for Industry 5.0 SDN

Builds on the MSN topology-learning microservice: a replicated multi-agent
control plane on top of Ryu with data-plane fast failover, intent-based operation
and grid-aware (Internet-of-Energy) routing.

```
controller/remas_emitter.py   Ryu southbound gateway (events -> MQTT, two-table pipeline)
remas/                        agents: topology, routing, resilience, flowbuilder, intent, green
config/intents.yaml           operator intents (traffic classes, protection, engineered flows)
docker-compose.yml            2 brokers + 2 Ryu + 12 agent replicas (host networking)
experiments/                  Mininet topologies and experiments E1-E6 (+ check_stack.py)
tools/                        probes, analyze.py (macros + figures), remasctl.py (operator CLI)
analysis/model_eval.py        analytical evaluation (coverage, state, scaling, NC bounds, energy)
tests/test_graphs.py          exhaustive data-plane simulation of the protection modes
tests/test_security.py        TLS + ACL checks of the secure bus profile
scripts/                      setup_ubuntu.sh, setup_native.sh, run_all.sh, run_native.sh,
                              make_mqtt_security.sh, collect_env.sh
```

Quick start (Ubuntu 22.04/24.04, from this folder; the manuscript folder sits next to it as ../paper):

```bash
chmod +x scripts/*.sh
sudo scripts/setup_ubuntu.sh            # Mininet, OVS, Mosquitto, Docker, Python deps; then log out/in
cp .env.example .env
docker compose build && docker compose up -d
sudo python3 experiments/check_stack.py # must end with "ping all: 0.0"
python3 tests/test_graphs.py            # ends with "ok"
sudo -E PAPER=../paper scripts/run_all.sh   # full campaign E1-E6, writes macros + figures into ../paper
```

Never run `sudo mn -c` while the stack is up: it kills `ryu-manager` and deletes `/tmp/*.log`.
`secrets/` (made by scripts/make_mqtt_security.sh) holds keys and passwords: keep it private.

Step-by-step instructions, options and troubleshooting: **REPRODUCE.md**.
