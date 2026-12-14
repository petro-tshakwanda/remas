"""Shortest-path (routing) agent.

Knowledge: kb/topology (+ kb/weights from the green agent).
Output   : plan/primary (retained) with two routing profiles:
           * latency : min-hop trees, used by time-critical classes
           * green   : energy-aware trees, used by best-effort traffic
"""
from __future__ import annotations

import logging
import time

from ..agentbase import Agent
from ..core import graphs

log = logging.getLogger("remas.routing")


class RoutingAgent(Agent):
    role = "routing"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.kb, self.kb_ts = None, None
        self.weights, self.weights_mode = None, "normal"
        self._last_latency_sig = None

    def setup(self):
        self.bus.subscribe("kb/topology", self.on_kb)
        self.bus.subscribe("kb/weights", self.on_weights)

    def on_kb(self, topic, data):
        self.kb, self.kb_ts = data.get("content"), data.get("ts")
        self.recompute("kb")

    def on_weights(self, topic, data):
        c = data.get("content") or {}
        self.weights_mode = c.get("mode", "normal")
        w = c.get("weights")
        self.weights = {(int(a), int(b)): float(x) for a, b, x in w} if w else None
        self.recompute("weights")

    def republish(self):
        self.recompute("republish")

    def on_lead(self):
        self.recompute("lead")

    def recompute(self, why):
        if not self.is_leader or not self.kb:
            return
        t0 = time.perf_counter()
        lat = graphs.primary_entries(self.kb)
        grn = graphs.primary_entries(self.kb, self.weights) if self.weights else lat
        ms = (time.perf_counter() - t0) * 1e3
        self.bus.publish("plan/primary", {"kb_ts": self.kb_ts, "kb_version": self.kb.get("version"),
                                          "green_mode": self.weights_mode,
                                          "profiles": {"latency": lat, "green": grn}}, retain=True)
        self.bus.event("primary_computed", why=why, compute_ms=ms, entries=len(lat) + len(grn),
                       kb_version=self.kb.get("version"))
