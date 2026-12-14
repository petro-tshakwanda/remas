"""Shared helpers for the Mininet experiments (run with: sudo python3 experiments/<e>.py ...)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from functools import partial

from mininet.log import setLogLevel
from mininet.net import Mininet
from mininet.node import OVSSwitch, RemoteController

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
TOOLS = os.path.join(ROOT, "tools")
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
from remas.hostclient import HostClient  # noqa: E402  (also loads ./.env)


def now_ns():
    return time.time_ns()


class Watcher:
    """Mirrors the REMAS bus inside the experiment process."""

    def __init__(self):
        self.lock = threading.RLock()
        self.kb = self.primary = self.protection = None
        self.events, self.sdn, self.hb = [], [], {}
        topics = ("kb/topology", "plan/primary", "plan/protection", "remas/event", "sdn/event/#", "remas/hb/#")
        # one publishing client that fails over, plus one listener pinned to every
        # broker, so that no event is missed while a broker fails
        self.c = HostClient("experiment", (), on_message=None)
        self.listeners = [HostClient("experiment", topics, on_message=self._msg, pin=b) for b in self.c.brokers]
        self._seen = set()

    def _msg(self, c, u, m):
        try:
            d = json.loads(m.payload.decode() or "{}")
        except ValueError:
            return
        rx = now_ns()
        with self.lock:
            if m.topic in ("remas/event", "remas/hb/#") or m.topic.startswith("sdn/event/"):
                k = (m.topic, d.get("ts"), d.get("agent") or d.get("sender"), d.get("type"))
                if k in self._seen:
                    return
                self._seen.add(k)
            if m.topic == "kb/topology":
                self.kb = d.get("content")
            elif m.topic == "plan/primary":
                self.primary = d.get("content")
            elif m.topic == "plan/protection":
                self.protection = d.get("content")
            elif m.topic == "remas/event":
                d["rx"] = rx
                self.events.append(d)
            elif m.topic.startswith("sdn/event/"):
                self.sdn.append({"type": m.topic.rsplit("/", 1)[-1], "ts": d.get("ts"), "rx": rx,
                                 "content": d.get("content")})
            elif m.topic.startswith("remas/hb/"):
                self.hb[m.topic] = {"rx": rx, **d}

    def publish(self, topic, content, retain=False):
        self.c.publish(topic, content, retain=retain)

    # ------------------------------------------------------------------ #
    def wait(self, cond, timeout, step=0.05, what="condition"):
        t0 = time.time()
        while time.time() - t0 < timeout:
            with self.lock:
                try:
                    if cond():
                        return True
                except Exception:
                    pass
            time.sleep(step)
        print("[warn] timeout waiting for %s" % what)
        return False

    def kb_counts(self):
        kb = self.kb or {}
        und = {tuple(sorted((l["src"], l["dst"]))) for l in kb.get("links", [])}
        return len(kb.get("switches", [])), len(und), len(kb.get("hosts", []))

    def events_since(self, t_ns, etype=None, role=None):
        with self.lock:
            return [e for e in self.events if e.get("ts", 0) >= t_ns and
                    (etype is None or e.get("type") == etype) and (role is None or e.get("role") == role)]

    def alive_replicas(self, role, max_age_ms=500):
        now = now_ns()
        with self.lock:
            return sorted(k.rsplit("/", 1)[-1] for k, v in self.hb.items()
                          if k.startswith("remas/hb/%s/" % role) and not v.get("dead") and
                          now - v["rx"] < max_age_ms * 1e6)

    def path(self, src_ip, dst_ip, profile="latency"):
        """Switch path for src->dst taken from the routing plan actually in force."""
        with self.lock:
            kb, pr = self.kb, self.primary
        if not kb or not pr:
            return []
        hosts = {h["ip"]: h for h in kb["hosts"]}
        if src_ip not in hosts or dst_ip not in hosts:
            return []
        nh = {e["dpid"]: e["nh"] for e in pr["profiles"][profile] if e["dst_ip"] == dst_ip}
        cur, egress, path = hosts[src_ip]["dpid"], hosts[dst_ip]["dpid"], []
        path.append(cur)
        while cur != egress and len(path) < 64:
            cur = nh.get(cur)
            if cur is None:
                return []
            path.append(cur)
        return path


def make_net(topo, userspace=False, controllers=None):
    """Switches connect to every controller in REMAS_CONTROLLERS
    (default: the two Ryu instances 127.0.0.1:6653 and 127.0.0.1:6654)."""
    sw = partial(OVSSwitch, protocols="OpenFlow13", datapath="user" if userspace else "kernel")
    net = Mininet(topo=topo, switch=sw, controller=None, autoSetMacs=True, build=True, waitConnected=False)
    ctl = controllers or os.environ.get("REMAS_CONTROLLERS", "127.0.0.1:6653,127.0.0.1:6654")
    for i, c in enumerate(x.strip() for x in ctl.split(",") if x.strip()):
        ip, _, port = c.partition(":")
        net.addController(RemoteController("c%d" % i, ip=ip, port=int(port or 6653)))
    net.userspace = userspace
    return net


# --------------------------------------------------------------------------- #
# Failure injection
# --------------------------------------------------------------------------- #
def intf_between(net, a_dpid, b_dpid):
    """(interface on sA towards sB, interface on sB towards sA)."""
    a, b = net.get("s%d" % a_dpid), net.get("s%d" % b_dpid)
    for ia, ib in a.connectionsTo(b):
        return ia, ib
    raise ValueError("no link s%d-s%d" % (a_dpid, b_dpid))


def inter_switch_intfs(net):
    out = []
    for s in net.switches:
        for intf in s.intfList():
            if intf.link is None:
                continue
            other = intf.link.intf1 if intf.link.intf2 == intf else intf.link.intf2
            if other.node in net.switches:
                out.append(intf)
    return out


def enable_bfd(net, min_ms=10):
    """BFD on every inter-switch port: a port whose BFD session is down is not
    'live', so fast-failover groups leave it even though its carrier is up."""
    for intf in inter_switch_intfs(net):
        sh("ovs-vsctl set interface %s bfd:enable=true bfd:min_tx=%d bfd:min_rx=%d" % (intf.name, min_ms, min_ms))


def fail(net, kind, u, v=None):
    """Inject a failure; returns a function that repairs it.
    kind: link   - carrier loss on link (u, v)            [Mininet link down]
          node   - switch u fails: every link of u down
          gray   - silent loss on (u, v): carrier stays up [tc netem loss 100%, kernel datapath]
          bfdoff - the peer of u on (u, v) stops answering BFD (gray-failure proxy that also
                   works with the userspace datapath; needs --bfd)"""
    if kind == "link":
        net.configLinkStatus("s%d" % u, "s%d" % v, "down")
        return lambda: net.configLinkStatus("s%d" % u, "s%d" % v, "up")
    if kind == "node":
        sw = net.get("s%d" % u)
        peers = sorted({(intf.link.intf1 if intf.link.intf2 == intf else intf.link.intf2).node.name
                        for intf in sw.intfList() if intf.link is not None})
        for p in peers:
            net.configLinkStatus(sw.name, p, "down")
        return lambda: [net.configLinkStatus(sw.name, p, "up") for p in peers]
    ia, ib = intf_between(net, u, v)
    if kind == "gray":
        for i in (ia, ib):
            sh("tc qdisc replace dev %s root netem loss 100%%" % i.name)
        return lambda: [sh("tc qdisc del dev %s root" % i.name) for i in (ia, ib)]
    if kind == "bfdoff":
        sh("ovs-vsctl set interface %s bfd:enable=false" % ib.name)
        return lambda: sh("ovs-vsctl set interface %s bfd:enable=true" % ib.name)
    raise ValueError(kind)


def start_and_learn(net, w: Watcher, n_sw, n_links, timeout=60):
    """Start the network, wait for topology discovery, then make every host talk once."""
    t0 = now_ns()
    net.start()
    net.staticArp()
    if getattr(net, "userspace", False):
        # OVS userspace datapath + veth: disable TX checksum offload or UDP is dropped
        for h in net.hosts:
            for intf in h.intfList():
                h.cmd("ethtool -K %s tx off >/dev/null 2>&1" % intf.name)
    ok = w.wait(lambda: w.kb_counts()[:2] == (n_sw, n_links), timeout, what="topology discovery")
    t_topo = now_ns()
    hosts = net.hosts
    # each host sends a few packets to its successor: enough for edge-port learning
    for i, h in enumerate(hosts):
        dst = hosts[(i + 1) % len(hosts)]
        h.cmd("ping -c1 -W1 %s >/dev/null 2>&1 &" % dst.IP())
    w.wait(lambda: w.kb_counts()[2] == len(hosts), timeout, what="host learning")
    t_hosts = now_ns()
    return {"discovery_ok": ok, "t_start": t0, "t_topo": t_topo, "t_hosts": t_hosts}


def wait_converged(w: Watcher, protected=True, timeout=30):
    """Wait until the flow builder applied a plan for the current KB (with protection if asked)."""
    def cond():
        kbv = (w.kb or {}).get("version")
        ap = [e for e in w.events if e.get("type") == "fb_applied" and e.get("kb_version") == kbv]
        if not ap:
            return False
        if protected and not ap[-1].get("protected"):
            return False
        return True
    ok = w.wait(cond, timeout, what="flow installation")
    time.sleep(0.5)
    return ok


def start_rx(host, port, out_csv, duration):
    return host.popen(["python3", os.path.join(TOOLS, "probe_rx.py"), "--port", str(port),
                       "--out", out_csv, "--duration", str(duration)])


def start_tx(host, dst_ip, port, rate, duration, size=64):
    return host.popen(["python3", os.path.join(TOOLS, "probe_tx.py"), "--dst", dst_ip, "--port", str(port),
                       "--rate", str(rate), "--duration", str(duration), "--size", str(size)])


def link_between(net, a_dpid, b_dpid):
    a, b = "s%d" % a_dpid, "s%d" % b_dpid
    return a, b


def ensure_dir(p):
    os.makedirs(p, exist_ok=True)
    return p


def save_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=1)


def sh(cmd):
    return subprocess.run(cmd, shell=True, capture_output=True, text=True).stdout
