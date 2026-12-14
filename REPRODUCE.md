# Reproducing the REMAS experiments from scratch (Ubuntu only)

This guide takes a fresh Ubuntu machine to a compiled manuscript whose every
number and figure comes from your own runs. Each step says **where** to run the
commands. Commands that start with `sudo` need administrator rights.

> **Golden rule:** never run `sudo mn -c` while the REMAS stack is running. It
> also kills `ryu-manager` and deletes `/tmp/*.log`. The campaign script cleans
> Mininet itself, before it (re)starts the stack.

---

## 0. What you need

| Item | Requirement |
|---|---|
| OS | Ubuntu 22.04 LTS or 24.04 LTS, x86-64, bare metal or a VM |
| CPU / RAM / disk | 4 or more cores, 8 GB RAM or more, 20 GB free disk |
| Kernel | the `openvswitch` kernel module must load (`sudo modprobe openvswitch`). Most VMs (VirtualBox, VMware, KVM, Hyper-V) allow it; containers and WSL do not |
| Rights | a user with `sudo` |
| Network | Internet access for packages and Docker images |
| Files | `remas-kit.zip` (code) and `paper.zip` (manuscript) |

Run everything on one machine. Close other heavy programs: all components share
the host, and the measured times include their contention.

---

## 1. Place the files

**Where:** a terminal on the Ubuntu machine, in your home folder.

```bash
mkdir -p ~/remas && cd ~/remas
# copy remas-kit.zip and paper.zip here (USB stick, scp, browser download ...)
sudo apt-get update && sudo apt-get install -y unzip
unzip remas-kit.zip      # -> ~/remas/remas-kit
unzip paper.zip          # -> ~/remas/paper
ls                       # remas-kit  paper
```

The campaign writes its numbers and figures into `../paper` relative to the kit,
so keep both folders side by side.

---

## 2. Install the system (once)

**Where:** `~/remas/remas-kit`

```bash
cd ~/remas/remas-kit
chmod +x scripts/*.sh
sudo scripts/setup_ubuntu.sh
```

This installs Mininet, Open vSwitch, Mosquitto (its system service is disabled
so that it cannot occupy port 1883), Docker Engine with the compose plugin,
and the Python packages for experiments and analysis (paho-mqtt 1.6.1,
networkx, requests, PyYAML, matplotlib, SciPy). It ends with `Mininet OK`.

**Log out and log in again** (or reboot) so that your user can run `docker`.

Verify:

```bash
docker run --rm hello-world          # prints "Hello from Docker!"
lsmod | grep openvswitch             # one line: kernel datapath available
sudo ovs-vsctl show                  # prints an OVS id, no error
python3 -c "import scipy, paho.mqtt, networkx, yaml, matplotlib; print('python ok')"
```

---

## 3. Build the containers and configure

**Where:** `~/remas/remas-kit`

```bash
docker compose build          # Ryu 4.34 image (Python 3.9) and the agent image (Python 3.11)
cp .env.example .env          # default configuration: node-mode protection, bulk southbound, warm standby
```

`.env` settings that matter:

| Variable | Values | Meaning |
|---|---|---|
| `REMAS_PROTECTION` | 1 / 0 | data-plane protection on (REMAS) / off (reactive baseline) |
| `REMAS_PROTECTION_MODE` | node / link / dest | node bypass (default), link bypass, per-destination detours |
| `REMAS_SOUTHBOUND` | bulk / rest | bulk updates with OpenFlow barrier / one REST call per rule |
| `REMAS_HA_MODE` | warm / cold | flow-builder standby mode |
| `REMAS_MQTT_HOSTS` | `127.0.0.1:1883,127.0.0.1:1884` | broker fail-over list |
| `REMAS_RYU_REST` | `http://127.0.0.1:8080,http://127.0.0.1:8081` | controller fail-over list |

The campaign script rewrites `.env` for every configuration, so you rarely edit it.

---

## 4. Start the stack and check it

**Where:** `~/remas/remas-kit`

```bash
docker compose up -d                      # 2 brokers, 2 Ryu instances, 12 agent replicas
docker compose ps                         # every service "running" (agents-build exits, that is normal)
curl -s http://127.0.0.1:8090/health | python3 -m json.tool | head -40
```

In `/health`, each of the six roles (topology, routing, resilience, flowbuilder,
intent, green) must have one replica with `"leader": true`.

End-to-end check with the 13-switch factory topology (about one minute):

```bash
sudo python3 experiments/check_stack.py
```

It must report discovery ok, `converged: True`, a protection coverage of
`1.000`, FF groups and VLAN tag rules on the first switch, and end with
**`ping all: 0.0`** (0 % loss).

Operator CLI (any time the stack runs):

```bash
python3 tools/remasctl.py health          # leaders and last heartbeat of every replica
python3 tools/remasctl.py explain -n 20   # last 20 agent explanations
python3 tools/remasctl.py bounds          # network-calculus latency bounds of the intents
python3 tools/remasctl.py grid peak       # send a demand-response signal (normal|peak)
```

---

## 5. Unit tests and analytical evaluation (no emulation)

**Where:** `~/remas/remas-kit` (stack may be up or down)

```bash
python3 tests/test_graphs.py              # exhaustive data-plane simulation; ends with "ok"
python3 analysis/model_eval.py --paper ../paper
```

`model_eval.py` writes `results/model.json` and `../paper/model_macros.tex`
(coverage of link, switch and double failures for the three protection modes,
state, scaling up to 80 switches, network-calculus bounds, green-mode links).
These values are deterministic and should match the manuscript exactly.

---

## 6. Pilot campaign (about 15 minutes)

**Where:** `~/remas/remas-kit`. Use `tmux` so a lost SSH session does not stop it:

```bash
sudo apt-get install -y tmux && tmux new -s remas
```

Then:

```bash
sudo -E RUNS_E1=3 RUNS_E2=3 RUNS_E3=2 RUNS_E4=2 RUNS_E5=2 RUNS_E6=4 \
     PAPER=/tmp/pilot-paper scripts/run_all.sh 2>&1 | tee pilot.log
```

Check that `results/e1 … e6` hold one folder per configuration and that
`/tmp/pilot-paper/results_macros.tex` exists. **Pilot numbers are not for the
paper**: delete them before the real campaign.

```bash
sudo rm -rf results logs /tmp/pilot-paper
```

---

## 7. Full campaign (about 2–3 hours)

**Where:** `~/remas/remas-kit`, inside `tmux`

```bash
sudo -E PAPER=../paper scripts/run_all.sh 2>&1 | tee campaign.log
```

What it runs (defaults: 30 runs for E1, 20 for E2 and E6, 10 for E3–E5):

| Exp. | Configurations (folder `results/<exp>/<label>`) | What it measures |
|---|---|---|
| E1 | `proactive`, `node_proactive`, `gray_bfd`, `gray_nobfd` (node-mode protection); `reactive`, `node_reactive` (no protection, bulk); `reactive_rest` (no protection, per-rule REST) | outage after link, switch and silent failures; control-plane timeline |
| E2 | `warm`, `warm_lf`, `cold`, `cold_lf` | flow-builder crash, with/without a link failure during take-over |
| E3 | `idle`, `noqos`, `qos` | safety latency under a 2× best-effort flood |
| E4 | 7 topologies | discovery, convergence, knowledge size, agent times |
| E5 | `normal`, `peak` | green-mode idle links, best-effort hops, safety latency |
| E6 | `broker`, `broker_lf`, `ryu_lf` | broker or controller crash, agent fail-over, repair through the survivor |

At the end it records the testbed (`results/env.txt`), runs the analytical
evaluation and the analysis, and writes into `../paper`:
`results_macros.tex`, `model_macros.tex` and `figures/e1_outage.pdf`,
`e2_takeover.pdf`, `e3_latency_cdf.pdf`, `e4_scale.pdf`.
The complete summary with statistics (Mann–Whitney U, Holm-adjusted p,
Cliff's delta) is in `results/summary.json`.

Useful options (environment variables before `scripts/run_all.sh`):

| Variable | Example | Effect |
|---|---|---|
| `ONLY` | `ONLY="e1 e6"` | run only these experiments (analysis still runs over all results present) |
| `SKIP_DONE` | `SKIP_DONE=1` | skip configurations whose result folder exists (resume after an interruption) |
| `RUNS_E1` … `RUNS_E6` | `RUNS_E1=50` | repetitions |
| `STACK` | `STACK=native` | run without Docker (Section 10) |
| `SECURE` | `SECURE=1` | TLS + ACL bus, plus the security test (Section 8) |
| `XARGS` | `XARGS=--userspace` | OVS userspace datapath if the kernel module is missing (E3 and silent failures are then skipped; not for the paper) |

To resume after an interruption: `sudo -E SKIP_DONE=1 PAPER=../paper scripts/run_all.sh`.
To redo one configuration: delete its folder (`sudo rm -rf results/e1/gray_bfd`)
and resume.

---

## 8. Secure bus profile and security test

**Where:** `~/remas/remas-kit`

```bash
scripts/make_mqtt_security.sh             # private CA, server certificate, per-role passwords, ACL -> ./secrets, .env.secure
sudo -E SECURE=1 ONLY="e1" SKIP_DONE=1 PAPER=../paper scripts/run_all.sh
```

With `SECURE=1`, the campaign appends `.env.secure` to `.env` for every
configuration and, before the analysis, runs `tests/test_security.py`, which
must print four `PASS` lines and writes `results/security.json` (paper macros
`sec/passed`, `sec/total`). To run the whole campaign on the secure bus, use
`SECURE=1` in Section 7 instead.

Manual test with the stack up:

```bash
cp .env.example .env && cat .env.secure >> .env
docker compose up -d --force-recreate
python3 tests/test_security.py
```

`secrets/` holds private keys and passwords: **never publish or commit it**
(it is excluded by `.gitignore`).

---

## 9. Run single experiments by hand (optional)

**Where:** `~/remas/remas-kit`, stack running with the right `.env`
(`docker compose up -d --force-recreate` after every `.env` change).

```bash
sudo python3 experiments/e1_linkfail.py --label proactive --runs 30
sudo python3 experiments/e1_linkfail.py --label node_proactive --runs 30 --fail node
sudo python3 experiments/e1_linkfail.py --label gray_bfd --runs 30 --fail gray --bfd --duration 20
sudo python3 experiments/e2_agentfail.py --label warm_lf --runs 20 --linkfail
sudo python3 experiments/e3_qos.py --runs 10                       # needs REMAS_QOS=1
sudo python3 experiments/e4_scale.py --runs 10
sudo python3 experiments/e5_green.py --runs 10
sudo python3 experiments/e6_infra.py --label ryu_lf --target ryu --linkfail --runs 20 --stack docker
python3 tools/analyze.py --results results --paper ../paper
```

---

## 10. Without Docker (native stack, optional)

**Where:** `~/remas/remas-kit`

```bash
sudo scripts/setup_native.sh              # Python 3.9 + Ryu 4.34 in /opt/ryu-venv (via uv), agent packages
docker compose down                       # free the ports if the Docker stack ran
cp .env.example .env
scripts/run_native.sh                     # start: 2 brokers, 2 Ryu, 12 agents; logs in ./logs
sudo python3 experiments/check_stack.py
scripts/run_native.sh stop
sudo -E STACK=native PAPER=../paper scripts/run_all.sh     # campaign on the native stack
```

---

## 11. Build the manuscript

**Where:** `~/remas/paper`

```bash
sudo apt-get install -y texlive-latex-extra texlive-science texlive-fonts-extra \
     texlive-publishers texlive-humanities texlive-font-utils ghostscript
cd ~/remas/paper
pdflatex remas_electronics && bibtex remas_electronics && pdflatex remas_electronics && pdflatex remas_electronics
xdg-open remas_electronics.pdf
```

Any value still printed as a red `[key]` was not produced by your campaign
(for example `e1/gray_bfd/...` when silent failures were skipped). Then finish
the text:

1. Testbed paragraph (Section 6.1): copy CPU, cores, RAM, Ubuntu, kernel, OVS,
   Docker and Python versions from `~/remas/remas-kit/results/env.txt`.
2. Every red `[TODO: ...]`: check each interpretation sentence against your
   numbers and Table 9 (hypothesis tests), then delete the marker.
3. Repository URL and Zenodo DOI in the Data Availability Statement.
4. Author contributions, conflicts of interest and the GenAI disclosure.

---

## 12. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `check_stack.py` hangs at discovery or `ping all` > 0 | Ryu not running (e.g. after `mn -c`): `docker compose restart ryu-a ryu-b`, then re-run |
| `/health` has fewer than 6 leaders | `docker compose logs --tail 50 <service>`; restart with `docker compose up -d --force-recreate` |
| `Address already in use` on 1883/1884/6653/8080 | a system Mosquitto or an old stack: `sudo systemctl disable --now mosquitto`; `scripts/run_native.sh stop`; `docker compose down` |
| `modprobe: FATAL: Module openvswitch not found` | the VM/kernel lacks OVS: install `linux-modules-extra-$(uname -r)` and reboot, or use another VM type |
| UDP probes lose everything with `--userspace` | expected without checksum fix; the scripts disable TX offload automatically; prefer the kernel datapath |
| E6 stops with "did not come back on port" | a killed broker/controller did not restart: check `docker compose ps` (or `RYU_VENV` for native), restart, resume with `SKIP_DONE=1` after deleting that E6 folder |
| Docker permission denied | log out/in after setup, or `newgrp docker` |
| Stale Mininet after a crash (only when the stack is stopped) | `docker compose down; sudo mn -c; docker compose up -d` |

---

## 13. Files

| Path | Purpose |
|---|---|
| `controller/remas_emitter.py` | Ryu app: events → MQTT, two-table pipeline, bulk endpoint `/remas/bulk` with barriers, heartbeat, snapshot |
| `remas/agents/*.py` | topology, routing, resilience, flowbuilder, intent, green agents |
| `remas/core/graphs.py` | trees, protection modes (dest/link/node), tag allocator, data-plane simulator |
| `remas/core/nc.py` | network-calculus admission (Equations 1–2 of the paper) |
| `remas/bus.py`, `remas/ha.py`, `remas/agentbase.py` | broker fail-over, TLS/credentials, heartbeat and leader election |
| `config/intents.yaml` | operator intents of the case study (classes, token buckets, deadlines, endpoints) |
| `docker-compose.yml`, `docker/` | containers, broker configs (plain and secure) |
| `scripts/setup_ubuntu.sh`, `setup_native.sh` | installation |
| `scripts/run_all.sh` | full campaign E1–E6 + analysis |
| `scripts/run_native.sh` | stack without Docker; component kill/start for E6 |
| `scripts/make_mqtt_security.sh` | CA, certificates, passwords, ACL |
| `scripts/collect_env.sh` | testbed description → `results/env.txt` |
| `experiments/` | Mininet topologies (`topos.py`), helpers (`common.py`), E1–E6, `check_stack.py` |
| `tools/analyze.py` | statistics, LaTeX macros, figures |
| `tools/remasctl.py` | operator CLI |
| `analysis/model_eval.py` | analytical evaluation, paper macros |
| `tests/test_graphs.py`, `tests/test_security.py` | protection proofs by simulation; bus security |
