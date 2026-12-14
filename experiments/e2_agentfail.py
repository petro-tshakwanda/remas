#!/usr/bin/env python3
"""E2 - Control-plane resilience: crash of the active flow-builder agent.

Probes (safety + best effort) run for --duration seconds.  At t=1.5 s the
current flow-builder leader is crashed (os._exit) via remas/fault/role/flowbuilder.
With --linkfail, a link on the safety path fails --lf-delay ms after the crash,
i.e. while the control plane is still taking over.

Measured: detection time (standby sees LWT/heartbeat loss), take-over time
(became_leader), ready time (state synchronised), re-convergence after the
link failure (first fb_applied of the new leader) and data-plane outage.

  sudo python3 experiments/e2_agentfail.py --label warm --runs 20
  sudo python3 experiments/e2_agentfail.py --label warm_lf --runs 20 --linkfail
"""
import argparse
import os
import time

from common import (Watcher, ensure_dir, make_net, now_ns, save_json, start_and_learn, start_rx, start_tx,
                    wait_converged)
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--pair", default="safety")
ap.add_argument("--label", required=True)
ap.add_argument("--runs", type=int, default=20)
ap.add_argument("--rate", type=float, default=1000.0)
ap.add_argument("--duration", type=float, default=5.0)
ap.add_argument("--crash-at", type=float, default=1.5)
ap.add_argument("--linkfail", action="store_true")
ap.add_argument("--lf-delay", type=float, default=20.0, help="ms after the crash")
ap.add_argument("--role", default="flowbuilder")
ap.add_argument("--userspace", action="store_true")
ap.add_argument("--out", default="results/e2")
a = ap.parse_args()

setLogLevel("warning")
topo, meta = TOPOS[a.topo]()
out = ensure_dir(os.path.join(a.out, a.label))
w = Watcher()
net = make_net(topo, userspace=a.userspace)
try:
    start_and_learn(net, w, meta["switches"], meta["links"])
    wait_converged(w, protected=True)
    src, dst = (net.get(n) for n in meta["pairs"][a.pair])
    for run in range(a.runs):
        if not w.wait(lambda: len(w.alive_replicas(a.role)) >= 2, 60, what="two %s replicas" % a.role):
            print("standby replica missing - is the restart policy active?")
        path = w.path(src.IP(), dst.IP())
        f_s = os.path.join(out, "run%02d_safety.csv" % run)
        f_b = os.path.join(out, "run%02d_be.csv" % run)
        rx = [start_rx(dst, 5000, f_s, a.duration + 1.0), start_rx(dst, 6000, f_b, a.duration + 1.0)]
        time.sleep(0.3)
        tx = [start_tx(src, dst.IP(), 5000, a.rate, a.duration), start_tx(src, dst.IP(), 6000, a.rate, a.duration)]
        time.sleep(a.crash_at)
        t_crash = now_ns()
        w.publish("remas/fault/role/%s" % a.role, {"kind": "crash"})
        failed = None
        if a.linkfail and len(path) >= 2:
            time.sleep(a.lf_delay / 1000.0)
            u, v = path[0], path[1]
            failed = [u, v]
            t_lf = now_ns()
            net.configLinkStatus("s%d" % u, "s%d" % v, "down")
        for p in tx + rx:
            p.wait()
        save_json(os.path.join(out, "run%02d_meta.json" % run), {
            "run": run, "label": a.label, "role": a.role, "t_crash_cmd_ns": t_crash,
            "failed_link": failed, "t_fail_ns": t_lf if failed else None, "path": path, "rate": a.rate,
            "events": w.events_since(t_crash - 10 ** 8)})
        if failed:
            net.configLinkStatus("s%d" % failed[0], "s%d" % failed[1], "up")
            w.wait(lambda: w.kb_counts()[1] == meta["links"], 30, what="link rediscovery")
        wait_converged(w, protected=True)
        time.sleep(1.5)
        print("run %d done" % run)
finally:
    net.stop()
