"""Resilience agent: proactive, data-plane-local protection of safety-critical flows.

For every switch u on the latency tree towards egress switch a and every
protected traffic class, it pre-computes a backup path and asks the flow
builder to install
  * an OpenFlow FAST-FAILOVER group at u (bucket 1 = primary port,
    bucket 2 = push VLAN tag + backup port), and
  * tag-switched rules along the backup path (table 0).
When a link or a switch fails, the switch adjacent to the failure flips to the
backup bucket without any controller round-trip.

REMAS_PROTECTION_MODE selects the scheme (see core.graphs.protection_plan):
  node (default) next-next-hop bypass, shared by destinations; protects
                 against single link AND single switch failures
  link           facility link bypass, shared by destinations
  dest           per-destination detours (the first REMAS design)
REMAS_PROTECTION=0 turns the agent into a no-op so the same stack can be
measured in purely reactive mode.
"""
from __future__ import annotations

import logging
import os
import time

from ..agentbase import Agent
from ..core import graphs

log = logging.getLogger("remas.resilience")


class ResilienceAgent(Agent):
    role = "resilience"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.enabled = os.environ.get("REMAS_PROTECTION", "1") not in ("0", "false", "no")
        self.mode = os.environ.get("REMAS_PROTECTION_MODE", "node")
        self.kb, self.kb_ts, self.intents = None, None, None
        self.alloc = graphs.TagAllocator()

    def setup(self):
        self.bus.subscribe("kb/topology", self.on_kb)
        self.bus.subscribe("kb/intents", self.on_intents)
        self.bus.subscribe("plan/protection", self.on_retained_plan)

    def on_retained_plan(self, topic, data):
        # seed the allocator so a new leader keeps the same tags/group ids
        if not self.is_leader:
            alloc = (data.get("content") or {}).get("alloc") or {}
            self.alloc = graphs.TagAllocator(alloc)

    def on_kb(self, topic, data):
        self.kb, self.kb_ts = data.get("content"), data.get("ts")
        self.recompute()

    def on_intents(self, topic, data):
        self.intents = data.get("content")
        self.recompute()

    def republish(self):
        self.recompute()

    def on_lead(self):
        self.recompute()

    def protected_classes(self):
        out = {}
        for c in (self.intents or {}).get("classes", []):
            if c.get("protect"):
                out[c["name"]] = int(c.get("queue", 0))
        return out

    def recompute(self):
        if not self.is_leader or not self.kb or self.intents is None:
            return
        t0 = time.perf_counter()
        if self.enabled:
            plan = graphs.protection_plan(self.kb, self.protected_classes(), self.alloc, mode=self.mode)
        else:
            plan = {"mode": "off", "groups": [], "assign": [], "tagrules": [], "unprotected": [], "alloc": {}}
        ms = (time.perf_counter() - t0) * 1e3
        plan.update({"kb_ts": self.kb_ts, "kb_version": self.kb.get("version"), "enabled": self.enabled})
        self.bus.publish("plan/protection", plan, retain=True)
        n_a, n_u = len(plan["assign"]), len(plan["unprotected"])
        cov = n_a / float(n_a + n_u) if (n_a + n_u) else 0.0
        self.bus.event("protection_computed", compute_ms=ms, groups=len(plan["groups"]), mode=plan["mode"],
                       tag_rules=len(plan["tagrules"]), unprotected=n_u, coverage=cov,
                       kb_version=self.kb.get("version"))
        if self.enabled:
            msg = "Protection (%s mode) covers %.1f%% of (switch, egress, class) hops for classes %s." % (
                self.mode, 100 * cov, ", ".join(sorted(self.protected_classes())) or "none")
            if n_u:
                ex = plan["unprotected"][0]
                msg += " Example of an unprotectable hop: switch %d towards switch %d (%s)." % (
                    ex["dpid"], ex["egress"], ex["reason"])
            self.bus.explain(msg, coverage=cov)
        else:
            self.bus.explain("Proactive protection disabled: link failures are repaired reactively by re-routing.")
