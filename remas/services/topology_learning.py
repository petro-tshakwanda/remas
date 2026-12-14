"""Topology Learning microservice (TLM).

Consumes southbound events from the Ryu emitters (sdn/event/#), maintains the
network knowledge base (switches, links, hosts) and publishes it as a retained,
versioned message on kb/topology.  Every replica learns in parallel (hot
standby); only the leader publishes.

Event-source election: with several controllers, every emitter reports the
same switches, but their event streams interleave and can contradict each
other in time (a late "port down" from one after an "up" from the other).
The service therefore follows ONE emitter: the alive one (heartbeat on
remas/hb/emitter/<id>) with the lowest id.  When the active emitter changes,
it asks the new one for a full snapshot (sdn/cmd/snapshot/<id>) and replaces
its state with it.
"""
from __future__ import annotations

import json
import logging
import threading
import time

from ..agentbase import Agent
from ..bus import now_ns  # noqa: F401

log = logging.getLogger("remas.tlm")


class TopologyLearning(Agent):
    role = "topology"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.switches = {}
        self.links = set()  # (src, sport, dst, dport)
        self.suspended = set()  # links of ports that are down or not live (BFD); restored when live again
        self.down_ports = set()
        self.hosts = {}  # mac -> dict
        self.version = 0
        self._timer = None
        self._first_event_ns = None
        self.emitters = {}       # emitter id -> last heartbeat (ns)
        self.source = None       # active event source

    def setup(self):
        self.bus.subscribe("sdn/event/#", self.on_event)
        self.bus.subscribe("remas/hb/emitter/+", self.on_emitter_hb)
        threading.Thread(target=self._source_watch, daemon=True, name="source-watch").start()
        # a replica that (re)starts late seeds its state from the retained KB
        self.bus.subscribe("kb/topology", self.on_retained_kb)

    # ------------------------------------------------------------------ #
    def on_emitter_hb(self, topic, data):
        self.emitters[data.get("id") or topic.rsplit("/", 1)[-1]] = now_ns()

    def _source_watch(self):
        while True:
            time.sleep(0.1)
            now = now_ns()
            alive = sorted(e for e, t in self.emitters.items() if now - t < 500_000_000)
            if not alive:
                continue
            if self.source in alive:
                continue
            old, self.source = self.source, alive[0]
            self.bus.event("event_source", source=self.source, previous=old)
            if self.is_leader:
                self.bus.publish("kb/event_source", {"id": self.source}, retain=True)
            # ask the new source for everything it knows
            self.bus.publish("sdn/cmd/snapshot/%s" % self.source, {"reason": "source change"}, "REQUEST")

    def apply_snapshot(self, c):
        self.switches = {int(d): self.switches.get(int(d), {"ports": []}) for d in c.get("switches", [])}
        self.down_ports = {(int(d), int(p)) for d, p in c.get("down_ports", [])}
        links = {(int(a), int(ap), int(b), int(bp)) for a, ap, b, bp in c.get("links", [])}
        touch_down = lambda l: (l[0], l[1]) in self.down_ports or (l[2], l[3]) in self.down_ports
        self.links = {l for l in links if not touch_down(l) and l[0] in self.switches and l[2] in self.switches}
        self.suspended = {l for l in links if touch_down(l)}
        for h in c.get("hosts", []):
            d, p = int(h["dpid"]), int(h["port"])
            if d in self.switches and not self._inter_switch_port(d, p):
                self.hosts = {m: x for m, x in self.hosts.items() if x["ip"] != h["ip"]}
                self.hosts[h["mac"]] = {"mac": h["mac"], "ip": h["ip"], "dpid": d, "port": p}
        self.hosts = {m: h for m, h in self.hosts.items() if h["dpid"] in self.switches}

    def on_retained_kb(self, topic, data):
        kb = data.get("content") or {}
        with self._lock:
            if self.switches or not kb.get("switches"):
                return
            self.switches = {int(s): {"ports": []} for s in kb["switches"]}
            self.links = {(l["src"], l["src_port"], l["dst"], l["dst_port"]) for l in kb.get("links", [])}
            self.hosts = {h["mac"]: h for h in kb.get("hosts", [])}
            self.version = int(kb.get("version", 0))
        log.info("seeded state from retained KB v%s", self.version)

    # ------------------------------------------------------------------ #
    def _inter_switch_port(self, dpid, port):
        return any((l[0] == dpid and l[1] == port) or (l[2] == dpid and l[3] == port) for l in self.links)

    def on_event(self, topic, data):
        ev = topic.rsplit("/", 1)[-1]
        c = data.get("content", data)
        if self.source is not None and data.get("sender") not in (None, self.source):
            return  # duplicate stream of a non-active controller
        if ev == "snapshot":
            with self._lock:
                self.apply_snapshot(c)
            self.publish()
            return
        if self._first_event_ns is None:
            self._first_event_ns = now_ns()
        urgent = False
        changed = False
        with self._lock:
            if ev == "switch_enter":
                d = int(c["dpid"])
                # a new switch session: port states from an earlier session are void
                self.down_ports = {x for x in self.down_ports if x[0] != d}
                self.suspended = {l for l in self.suspended if l[0] != d and l[2] != d}
                if d not in self.switches:
                    self.switches[d] = {"ports": c.get("ports", [])}
                    changed = True
            elif ev == "switch_leave":
                d = int(c["dpid"])
                self.down_ports = {x for x in self.down_ports if x[0] != d}
                self.suspended = {l for l in self.suspended if l[0] != d and l[2] != d}
                if self.switches.pop(d, None) is not None:
                    self.links = {l for l in self.links if l[0] != d and l[2] != d}
                    self.hosts = {m: h for m, h in self.hosts.items() if h["dpid"] != d}
                    changed = urgent = True
            elif ev == "link_add":
                l = (int(c["src"]), int(c["src_port"]), int(c["dst"]), int(c["dst_port"]))
                self.suspended.discard(l)
                if l not in self.links and (l[0], l[1]) not in self.down_ports and (l[2], l[3]) not in self.down_ports:
                    self.links.add(l)
                    # a port that carries LLDP is not a host port
                    self.hosts = {m: h for m, h in self.hosts.items()
                                  if not ((h["dpid"], h["port"]) in ((l[0], l[1]), (l[2], l[3])))}
                    changed = True
                elif l not in self.links:
                    self.suspended.add(l)  # discovered while one end is down: restore when live
            elif ev == "link_delete":
                a, ap, b, bp = int(c["src"]), int(c["src_port"]), int(c["dst"]), int(c["dst_port"])
                before = len(self.links)
                self.links.discard((a, ap, b, bp))
                self.links.discard((b, bp, a, ap))
                self.suspended.discard((a, ap, b, bp))
                self.suspended.discard((b, bp, a, ap))
                changed = urgent = len(self.links) != before
            elif ev == "port_status":
                d, p = int(c["dpid"]), int(c["port"])
                dead = c.get("link_down") or c.get("reason") == "delete" or c.get("live") is False
                touch = lambda l: (l[0] == d and l[1] == p) or (l[2] == d and l[3] == p)
                if dead:
                    self.down_ports.add((d, p))
                    gone = {l for l in self.links if touch(l)}
                    if gone:
                        self.links -= gone
                        self.suspended |= gone
                        changed = urgent = True
                else:
                    self.down_ports.discard((d, p))
                    back = {l for l in self.suspended if touch(l) and (l[0], l[1]) not in self.down_ports
                            and (l[2], l[3]) not in self.down_ports}
                    if back:
                        self.suspended -= back
                        self.links |= back
                        changed = True
            elif ev == "host_seen":
                d, p = int(c["dpid"]), int(c["port"])
                if d in self.switches and not self._inter_switch_port(d, p):
                    h = {"mac": c["mac"], "ip": c["ip"], "dpid": d, "port": p}
                    if self.hosts.get(c["mac"]) != h:
                        # an IP can only live at one place
                        self.hosts = {m: x for m, x in self.hosts.items() if x["ip"] != c["ip"]}
                        self.hosts[c["mac"]] = h
                        changed = True
        if changed:
            if urgent:
                self.publish()
            else:
                self._debounce()

    def _debounce(self, delay=0.1):
        with self._lock:
            if self._timer is not None:
                return
            self._timer = threading.Timer(delay, self.publish)
            self._timer.daemon = True
            self._timer.start()

    def snapshot(self):
        return {
            "version": self.version,
            "switches": sorted(self.switches),
            "links": [{"src": a, "src_port": ap, "dst": b, "dst_port": bp} for a, ap, b, bp in sorted(self.links)],
            "hosts": sorted(self.hosts.values(), key=lambda h: h["ip"]),
        }

    def publish(self):
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self.version += 1
            kb = self.snapshot()
        if not self.is_leader:
            return
        size = len(json.dumps(kb))
        self.bus.publish("kb/topology", kb, retain=True)
        self.bus.event("kb_published", version=kb["version"], switches=len(kb["switches"]),
                       links=len(kb["links"]), hosts=len(kb["hosts"]), bytes=size,
                       since_first_event_ms=(now_ns() - (self._first_event_ns or now_ns())) / 1e6)

    def republish(self):
        self.publish()

    def on_lead(self):
        if self.source:
            self.bus.publish("kb/event_source", {"id": self.source}, retain=True)
        self.publish()
