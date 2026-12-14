#!/usr/bin/env python3
"""E6 - Infrastructure fail-over: crash of the active MQTT broker or of one Ryu
controller while traffic flows, optionally followed by a link failure that the
surviving control plane must repair.

Run i alternates between the A and B instance of the component, so every run
removes the instance the agents are actually using.

  sudo python3 experiments/e6_infra.py --target broker --label broker --runs 20
  sudo python3 experiments/e6_infra.py --target broker --label broker_lf --linkfail --runs 20
  sudo python3 experiments/e6_infra.py --target ryu    --label ryu_lf    --linkfail --runs 20
--stack native when the stack was started with scripts/run_native.sh.

Measured: data-plane outage of the safety and best-effort probes; time from
the crash until every agent replica has re-connected (bus_reconnected) and
until the retained knowledge is re-published; with --linkfail, time from the
link failure to the first repair applied by the flow builder.
"""
import argparse
import os
import time

from common import (ROOT, Watcher, ensure_dir, fail, make_net, now_ns, save_json, sh, start_and_learn, start_rx,
                    start_tx, wait_converged)
from topos import TOPOS
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--pair", default="safety")
ap.add_argument("--target", choices=["broker", "ryu"], required=True)
ap.add_argument("--label", required=True)
ap.add_argument("--runs", type=int, default=20)
ap.add_argument("--rate", type=float, default=1000.0)
ap.add_argument("--duration", type=float, default=6.0)
ap.add_argument("--kill-at", type=float, default=1.5)
ap.add_argument("--linkfail", action="store_true")
ap.add_argument("--lf-after", type=float, default=1.5, help="s after the crash")
ap.add_argument("--stack", choices=["docker", "native"], default="docker")
ap.add_argument("--userspace", action="store_true")
ap.add_argument("--out", default="results/e6")
a = ap.parse_args()

COMP = {"broker": ("mqtt-a", "mqtt-b", "broker-a", "broker-b"), "ryu": ("ryu-a", "ryu-b", "ryu-a", "ryu-b")}[a.target]


def kill(which):
    if a.stack == "docker":
        sh("cd %s && docker compose stop -t 0 %s" % (ROOT, COMP[which]))
    else:
        sh("cd %s && scripts/run_native.sh kill %s" % (ROOT, COMP[2 + which]))


PORTS = {"broker": None, "ryu": (6653, 6654)}


def port_open(port):
    import socket
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


def restore(which):
    if a.stack == "docker":
        sh("cd %s && docker compose start %s" % (ROOT, COMP[which]))
    else:
        sh("cd %s && scripts/run_native.sh start-one %s" % (ROOT, COMP[2 + which]))
    if a.target == "broker":
        from remas.bus import broker_list
        port = broker_list()[which][1]
    else:
        port = PORTS["ryu"][which]
    t0 = time.time()
    while not port_open(port):
        if time.time() - t0 > 30:
            raise SystemExit("%s did not come back on port %d - check the stack (RYU_VENV for native runs)"
                             % (COMP[which], port))
        time.sleep(0.2)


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
        which = run % 2
        path = w.path(src.IP(), dst.IP())
        f_s = os.path.join(out, "run%02d_safety.csv" % run)
        f_b = os.path.join(out, "run%02d_be.csv" % run)
        rx = [start_rx(dst, 5000, f_s, a.duration + 1.0), start_rx(dst, 6000, f_b, a.duration + 1.0)]
        time.sleep(0.3)
        tx = [start_tx(src, dst.IP(), 5000, a.rate, a.duration), start_tx(src, dst.IP(), 6000, a.rate, a.duration)]
        time.sleep(a.kill_at)
        t_kill = now_ns()
        kill(which)
        t_fail, repair, failed = None, None, None
        if a.linkfail and len(path) >= 2:
            time.sleep(a.lf_after)
            failed = [path[0], path[1]]
            t_fail = now_ns()
            repair = fail(net, "link", path[0], path[1])
        for p in tx + rx:
            p.wait()
        time.sleep(1.0)
        save_json(os.path.join(out, "run%02d_meta.json" % run), {
            "run": run, "label": a.label, "target": a.target, "instance": COMP[which], "t_kill_ns": t_kill,
            "t_fail_ns": t_fail, "failed_link": failed, "path": path, "rate": a.rate, "duration": a.duration,
            "events": w.events_since(t_kill - 10 ** 8)})
        restore(which)
        if repair:
            repair()
            w.wait(lambda: w.kb_counts()[1] == meta["links"], 60, what="link rediscovery")
        time.sleep(3.0)
        wait_converged(w, protected=True)
        print("run %d: killed %s%s" % (run, COMP[which], ", then failed s%d-s%d" % tuple(failed) if failed else ""))
    save_json(os.path.join(out, "setup.json"), {"args": vars(a), "meta": meta})
finally:
    net.stop()
