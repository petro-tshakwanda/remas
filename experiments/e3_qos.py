#!/usr/bin/env python3
"""E3 - Intent-driven isolation of safety traffic under congestion.

Needs the kernel OVS datapath (Linux HTB queues) and the stack started with
REMAS_QOS=1.  Every inter-switch port gets an HTB root of --bw Mbit/s with
three queues (0 best effort, 1 control/telemetry, 2 safety).  A best-effort
UDP flood (iperf) of --load x bw shares the path of the safety probe.

Conditions (repeated --runs times each):
  idle     : no flood
  noqos    : flood, intents map all classes to queue 0 (PUT /intents)
  qos      : flood, operator intents with dedicated queues (PUT /intents)

  sudo python3 experiments/e3_qos.py --runs 10
"""
import argparse
import json
import os
import time
import urllib.request

import yaml

from common import (ROOT, Watcher, ensure_dir, make_net, save_json, sh, start_and_learn, start_rx, start_tx,
                    wait_converged)
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--runs", type=int, default=10)
ap.add_argument("--bw", type=float, default=20.0, help="bottleneck Mbit/s")
ap.add_argument("--load", type=float, default=2.0, help="flood rate as multiple of bw")
ap.add_argument("--rate", type=float, default=500.0)
ap.add_argument("--duration", type=float, default=8.0)
ap.add_argument("--intent-api", default="http://127.0.0.1:8090")
ap.add_argument("--userspace", action="store_true", help="script smoke test only: HTB queues need the kernel datapath")
ap.add_argument("--out", default="results/e3")
a = ap.parse_args()


def put_intents(fname, force=False):
    with open(os.path.join(ROOT, "config", fname)) as f:
        d = yaml.safe_load(f)
    d["force"] = force  # the shared-queue baseline is deliberately not admissible
    body = json.dumps(d).encode()
    req = urllib.request.Request(a.intent_api + "/intents", data=body, method="PUT",
                                 headers={"Content-Type": "application/json"})
    print(urllib.request.urlopen(req, timeout=5).read().decode())


def setup_qos(net, bw_mbps):
    r = int(bw_mbps * 1e6)
    for s in net.switches:
        for intf in s.intfList():
            if intf.name == "lo" or not intf.link:
                continue
            other = intf.link.intf1 if intf.link.intf2 == intf else intf.link.intf2
            if other.node not in net.switches:
                continue  # only inter-switch ports
            sh("ovs-vsctl -- set port %s qos=@q -- --id=@q create qos type=linux-htb other-config:max-rate=%d "
               "queues:0=@q0 queues:1=@q1 queues:2=@q2 "
               "-- --id=@q0 create queue other-config:max-rate=%d other-config:priority=2 "
               "-- --id=@q1 create queue other-config:min-rate=%d other-config:max-rate=%d other-config:priority=1 "
               "-- --id=@q2 create queue other-config:min-rate=%d other-config:max-rate=%d other-config:priority=0"
               % (intf.name, r, r, int(0.3 * r), r, int(0.2 * r), r))


def clear_qos():
    sh("ovs-vsctl --all destroy qos; ovs-vsctl --all destroy queue")


setLogLevel("warning")
topo, meta = TOPOS[a.topo]()
out = ensure_dir(a.out)
w = Watcher()
net = make_net(topo, userspace=a.userspace)
try:
    start_and_learn(net, w, meta["switches"], meta["links"])
    wait_converged(w, protected=True)
    setup_qos(net, a.bw)
    src, dst = (net.get(n) for n in meta["pairs"]["safety"])
    bsrc, bdst = (net.get(n) for n in meta["pairs"]["bulk"])
    bdst.cmd("iperf -s -u -p 7000 >/dev/null 2>&1 &")
    for cond in ("idle", "noqos", "qos"):
        put_intents("intents_noqos.yaml" if cond == "noqos" else "intents.yaml", force=(cond == "noqos"))
        time.sleep(2.0)
        for run in range(a.runs):
            f = os.path.join(out, "%s_run%02d_safety.csv" % (cond, run))
            rx = start_rx(dst, 5000, f, a.duration + 1.0)
            if cond != "idle":
                bsrc.cmd("iperf -u -c %s -p 7000 -b %dM -t %d >/dev/null 2>&1 &" % (
                    bdst.IP(), int(a.load * a.bw), int(a.duration + 1)))
                time.sleep(1.0)
            tx = start_tx(src, dst.IP(), 5000, a.rate, a.duration - 1.0, size=200)
            tx.wait()
            rx.wait()
            time.sleep(2.0)
            print(cond, run)
    save_json(os.path.join(out, "setup.json"), {"args": vars(a), "meta": meta})
finally:
    put_intents("intents.yaml")
    clear_qos()
    net.stop()
