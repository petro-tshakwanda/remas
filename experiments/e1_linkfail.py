#!/usr/bin/env python3
"""E1 - Data-plane recovery after a failure on the path of a safety flow.

Two probes run in parallel between the same hosts:
  * safety class  (UDP 5000, protected when REMAS_PROTECTION=1)
  * best effort   (UDP 6000, never protected -> always reactive)
In run i, the i-th element of the current path fails 1.5 s after the probes start:
  --fail link    carrier loss of the i-th inter-switch link        (default)
  --fail node    the i-th intermediate switch fails (all its links)
  --fail gray    silent loss on the i-th link, carrier stays up    (kernel datapath)
  --fail bfdoff  peer stops answering BFD (gray-failure proxy, userspace too)
--bfd enables BFD (10 ms) on every inter-switch port before the runs.

Usage (Ubuntu, stack already running with the wanted .env):
  sudo python3 experiments/e1_linkfail.py --label proactive --runs 30
  sudo python3 experiments/e1_linkfail.py --label node_proactive --fail node --runs 30
  sudo python3 experiments/e1_linkfail.py --label gray_bfd --fail gray --bfd --runs 30
"""
import argparse
import os
import time

from common import (Watcher, enable_bfd, ensure_dir, fail, make_net, now_ns, save_json, start_and_learn, start_rx,
                    start_tx, wait_converged)
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--pair", default="safety", help="pair name from the topology meta")
ap.add_argument("--label", required=True, help="e.g. proactive | reactive")
ap.add_argument("--runs", type=int, default=30)
ap.add_argument("--rate", type=float, default=1000.0)
ap.add_argument("--duration", type=float, default=4.0)
ap.add_argument("--fail-at", type=float, default=1.5)
ap.add_argument("--userspace", action="store_true", help="OVS userspace datapath (no kernel module)")
ap.add_argument("--fail", choices=["link", "node", "gray", "bfdoff"], default="link")
ap.add_argument("--bfd", action="store_true", help="enable BFD on inter-switch ports")
ap.add_argument("--settle", type=float, default=1.0, help="s to wait after repair before the next run")
ap.add_argument("--out", default="results/e1")
a = ap.parse_args()

setLogLevel("warning")
topo, meta = TOPOS[a.topo]()
out = ensure_dir(os.path.join(a.out, a.label))
w = Watcher()
net = make_net(topo, userspace=a.userspace)
try:
    info = start_and_learn(net, w, meta["switches"], meta["links"])
    protected = "reactive" not in a.label
    if a.bfd:
        enable_bfd(net)
        time.sleep(3.0)
    wait_converged(w, protected=protected)
    src, dst = (net.get(n) for n in meta["pairs"][a.pair])
    for run in range(a.runs):
        path = w.path(src.IP(), dst.IP())
        if len(path) < (3 if a.fail == "node" else 2):
            print("path too short for this failure; aborting")
            break
        if a.fail == "node":
            u, v = path[1 + run % (len(path) - 2)], None
        else:
            i = run % (len(path) - 1)
            u, v = path[i], path[i + 1]
        f_s = os.path.join(out, "run%02d_safety.csv" % run)
        f_b = os.path.join(out, "run%02d_be.csv" % run)
        rx = [start_rx(dst, 5000, f_s, a.duration + 1.0), start_rx(dst, 6000, f_b, a.duration + 1.0)]
        time.sleep(0.3)
        t_start = now_ns()
        tx = [start_tx(src, dst.IP(), 5000, a.rate, a.duration), start_tx(src, dst.IP(), 6000, a.rate, a.duration)]
        time.sleep(a.fail_at)
        t_fail = now_ns()
        repair = fail(net, a.fail, u, v)
        for p in tx + rx:
            p.wait()
        evs = [e for e in w.events_since(t_fail - 10 ** 8)]
        sdn = [e for e in list(w.sdn) if e.get("rx", 0) >= t_fail - 10 ** 8]
        save_json(os.path.join(out, "run%02d_meta.json" % run), {
            "run": run, "label": a.label, "topo": a.topo, "pair": meta["pairs"][a.pair], "path": path,
            "failed_link": [u, v], "failure": a.fail, "bfd": a.bfd, "t_start_ns": t_start, "t_fail_ns": t_fail,
            "rate": a.rate,
            "events": evs, "sdn_events": sdn})
        n_links = meta["links"]
        repair()
        w.wait(lambda: w.kb_counts()[1] == n_links, 60, what="link rediscovery")
        wait_converged(w, protected=protected)
        time.sleep(a.settle)
        print("run %d: %s failure at %s on path %s" % (run, a.fail, "s%d" % u if v is None else "s%d-s%d" % (u, v), path))
    save_json(os.path.join(out, "setup.json"), {"args": vars(a), "learn": info, "meta": meta})
finally:
    net.stop()
