#!/usr/bin/env python3
"""E4 - Knowledge building and agent computation cost versus topology size
(extends Figs. 6-7 of the ICC 2024 paper to meshed industrial topologies).

  sudo python3 experiments/e4_scale.py --runs 10 --topos tree1 tree2 tree3 ring8 ring16 fattree4 factory
"""
import argparse
import os
import time

from common import Watcher, ensure_dir, make_net, now_ns, save_json, start_and_learn, wait_converged
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topos", nargs="+", default=["tree1", "tree2", "tree3", "ring8", "ring16", "fattree4", "factory"])
ap.add_argument("--runs", type=int, default=10)
ap.add_argument("--userspace", action="store_true")
ap.add_argument("--out", default="results/e4")
a = ap.parse_args()

setLogLevel("warning")
out = ensure_dir(a.out)
w = Watcher()
rows = []
for name in a.topos:
    for run in range(a.runs):
        topo, meta = TOPOS[name]()
        net = make_net(topo, userspace=a.userspace)
        try:
            t0 = now_ns()
            info = start_and_learn(net, w, meta["switches"], meta["links"])
            ok = wait_converged(w, protected=meta["links"] >= meta["switches"])  # trees cannot be protected
            t_conv = now_ns()
            ev = w.events_since(t0)
            kbp = [e for e in ev if e["type"] == "kb_published"]
            pr = [e for e in ev if e["type"] == "primary_computed"]
            pt = [e for e in ev if e["type"] == "protection_computed"]
            fb = [e for e in ev if e["type"] == "fb_applied"]
            rows.append({
                "topo": name, "run": run, "switches": meta["switches"], "links": meta["links"],
                "hosts": len(net.hosts), "discovery_ms": (info["t_topo"] - t0) / 1e6,
                "host_learning_ms": (info["t_hosts"] - info["t_topo"]) / 1e6,
                "convergence_ms": (t_conv - info["t_hosts"]) / 1e6, "converged": ok,
                "kb_updates": len(kbp), "kb_bytes_final": kbp[-1]["bytes"] if kbp else 0,
                "kb_bytes_total": sum(e["bytes"] for e in kbp),
                "primary_ms_max": max([e["compute_ms"] for e in pr] or [0]),
                "protection_ms_max": max([e["compute_ms"] for e in pt] or [0]),
                "fb_apply_ms_max": max([e["ms"] for e in fb] or [0]),
                "flows": fb[-1]["flows"] if fb else 0, "groups": fb[-1]["groups"] if fb else 0,
                "coverage": pt[-1]["coverage"] if pt else 0,
            })
            print(rows[-1])
        finally:
            net.stop()
            time.sleep(3.0)  # let the agents observe switch_leave
save_json(os.path.join(out, "e4_rows.json"), rows)
