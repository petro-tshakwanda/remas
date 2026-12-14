#!/usr/bin/env python3
"""Sanity check of a running REMAS stack: builds the factory topology, waits for
convergence, pings the safety pair, prints plan statistics and the flows/groups
of the first switch on the path.  Use it before any long experiment.

  sudo python3 experiments/check_stack.py            # kernel datapath
  sudo python3 experiments/check_stack.py --cli      # drop into the Mininet CLI afterwards
"""
import argparse
import time

from common import Watcher, make_net, sh, start_and_learn, wait_converged
from topos import TOPOS
from mininet.cli import CLI
from mininet.log import setLogLevel

ap = argparse.ArgumentParser()
ap.add_argument("--topo", default="factory")
ap.add_argument("--userspace", action="store_true")
ap.add_argument("--cli", action="store_true")
a = ap.parse_args()
setLogLevel("warning")
topo, meta = TOPOS[a.topo]()
w = Watcher()
net = make_net(topo, userspace=a.userspace)
try:
    info = start_and_learn(net, w, meta["switches"], meta["links"])
    print("discovery ok:", info["discovery_ok"], "KB (switches, links, hosts):", w.kb_counts())
    print("converged:", wait_converged(w, protected=meta["links"] >= meta["switches"]))
    fb = [e for e in w.events if e.get("type") == "fb_applied"]
    if fb:
        e = fb[-1]
        print("last apply: flows=%s groups=%s calls=%s failures=%s ms=%.1f" % (
            e["flows"], e["groups"], e["calls"], e["failures"], e["ms"]))
    pt = [e for e in w.events if e.get("type") == "protection_computed"]
    if pt:
        print("protection (%s mode) coverage: %.3f (groups=%s, tag rules=%s)" % (
            pt[-1].get("mode"), pt[-1]["coverage"], pt[-1]["groups"], pt[-1]["tag_rules"]))
    pair = meta["pairs"].get("safety")
    if pair:
        src, dst = net.get(pair[0]), net.get(pair[1])
        print("path %s -> %s:" % pair, w.path(src.IP(), dst.IP()))
        print(src.cmd("ping -c3 -i0.2 %s | tail -2" % dst.IP()))
        first = "s%d" % w.path(src.IP(), dst.IP())[0]
        print(sh("ovs-ofctl -O OpenFlow13 dump-groups %s | head -5" % first))
        print(sh("ovs-ofctl -O OpenFlow13 dump-flows %s table=1 | grep %s | head -6" % (first, dst.IP())))
        print(sh("ovs-ofctl -O OpenFlow13 dump-flows %s table=0 | grep dl_vlan | head -3" % first))
    print("ping all:", net.pingAll(timeout=1))
    if a.cli:
        CLI(net)
finally:
    net.stop()
