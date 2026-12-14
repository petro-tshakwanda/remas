#!/usr/bin/env python3
"""E5 - Grid-aware (Internet-of-Energy) operation.

Publishes a demand-response signal on grid/signal (normal -> peak -> normal),
as an energy-management system would, and records: idle links reported by the
green agent, best-effort path stretch, and the safety probe latency in each
phase (it must not change: safety classes are never re-routed for energy).

  sudo python3 experiments/e5_green.py --runs 10
"""
import argparse
import csv
import os
import time

from common import Watcher, ensure_dir, make_net, now_ns, save_json, start_and_learn, start_rx, start_tx, wait_converged
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--runs", type=int, default=10)
ap.add_argument("--rate", type=float, default=500.0)
ap.add_argument("--userspace", action="store_true")
ap.add_argument("--out", default="results/e5")
a = ap.parse_args()

setLogLevel("warning")
topo, meta = TOPOS[a.topo]()
out = ensure_dir(a.out)
w = Watcher()
net = make_net(topo, userspace=a.userspace)
rows = []
try:
    start_and_learn(net, w, meta["switches"], meta["links"])
    wait_converged(w, protected=True)
    src, dst = (net.get(n) for n in meta["pairs"]["safety"])
    hosts = [h.IP() for h in net.hosts]
    for run in range(a.runs):
        for mode in ("normal", "peak"):
            t0 = now_ns()
            w.publish("grid/signal", {"mode": mode, "source": "e5", "price": 0.12 if mode == "normal" else 0.45},
                      retain=True)
            w.wait(lambda: any(e.get("type") == "green_state" and e.get("mode") == mode and e["ts"] >= t0
                               for e in w.events), 10, what="green state %s" % mode)
            time.sleep(1.0)
            gs = [e for e in w.events_since(t0, "green_state") if e.get("mode") == mode]
            # path stretch of best-effort traffic over all host pairs
            lat_h = grn_h = 0
            for s in hosts:
                for d in hosts:
                    if s != d:
                        lat_h += max(len(w.path(s, d, "latency")) - 1, 0)
                        grn_h += max(len(w.path(s, d, "green")) - 1, 0)
            f = os.path.join(out, "run%02d_%s_safety.csv" % (run, mode))
            rx = start_rx(dst, 5000, f, 4.0)
            time.sleep(0.2)
            start_tx(src, dst.IP(), 5000, a.rate, 3.0).wait()
            rx.wait()
            rows.append({"run": run, "mode": mode, "idle_links": gs[-1]["idle_links"] if gs else None,
                         "links": gs[-1]["links"] if gs else None,
                         "be_hops_latency": lat_h, "be_hops_green": grn_h, "safety_csv": f})
            print(rows[-1])
    w.publish("grid/signal", {"mode": "normal", "source": "e5"}, retain=True)
    save_json(os.path.join(out, "e5_rows.json"), rows)
finally:
    net.stop()
