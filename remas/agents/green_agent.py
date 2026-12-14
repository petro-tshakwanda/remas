"""Green (grid-aware) agent: couples the network to Smart-Grid / Internet-of-Energy signals.

Listens to grid/signal, e.g. {"mode": "peak", "price": 0.41, "carbon_g_per_kwh": 520}
published by an energy-management system or a demand-response aggregator.

In 'peak' mode it publishes energy-aware link weights (kb/weights) so that
best-effort traffic is concentrated on links that must stay awake anyway for
the engineered critical flows (endpoint pairs declared in the intents).  Links
left without traffic - including pre-installed backup paths, which only carry
packets after a failure - are candidates for IEEE 802.3az low-power idle, whose
wake-up takes microseconds and therefore does not delay fast failover.
Safety-critical classes are never re-routed by this agent.

Human-in-the-loop: with REMAS_GREEN_AUTO=0 a proposal is published on
remas/proposal and only enacted after an operator approves it on
remas/approval/<proposal_id> (see tools/approve.py).
"""
from __future__ import annotations

import logging
import os
import uuid

from ..agentbase import Agent
from ..core import graphs

log = logging.getLogger("remas.green")


class GreenAgent(Agent):
    role = "green"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.kb = self.primary = self.protection = self.intents = None
        self.mode = "normal"
        self.penalty = float(os.environ.get("REMAS_GREEN_PENALTY", "4"))
        self.auto = os.environ.get("REMAS_GREEN_AUTO", "1") not in ("0", "false", "no")
        self.pending = {}
        self._last = None

    def setup(self):
        self.bus.subscribe("kb/topology", self.on_kb)
        self.bus.subscribe("plan/primary", self.on_primary)
        self.bus.subscribe("plan/protection", self.on_protection)
        self.bus.subscribe("grid/signal", self.on_grid)
        self.bus.subscribe("remas/approval/+", self.on_approval)
        self.bus.subscribe("kb/intents", self.on_intents)

    def on_intents(self, t, d):
        self.intents = d.get("content")
        self.recompute()

    def on_kb(self, t, d):
        self.kb = d.get("content")
        self.recompute()

    def on_primary(self, t, d):
        self.primary = d.get("content")
        self.recompute()

    def on_protection(self, t, d):
        self.protection = d.get("content")
        self.recompute()

    def on_grid(self, t, d):
        c = d.get("content", d)
        want = c.get("mode", "normal")
        if want == self.mode:
            self._last_state = None  # re-announce the current state
            self.recompute()
            return
        if want == "peak" and not self.auto:
            pid = uuid.uuid4().hex[:8]
            self.pending[pid] = want
            self.bus.publish("remas/proposal", {"id": pid, "action": "enter_green_mode",
                                                "summary": self.summary_text()}, performative="PROPOSE")
            self.bus.explain("Grid peak signal received; awaiting operator approval for proposal %s." % pid)
            return
        self.mode = want
        self._last_state = None
        self.recompute(force=True)

    def on_approval(self, t, d):
        pid = t.rsplit("/", 1)[-1]
        c = d.get("content", d)
        if pid in self.pending and c.get("approve"):
            self.mode = self.pending.pop(pid)
            self._last_state = None
            self.bus.explain("Operator approved proposal %s; entering %s mode." % (pid, self.mode))
            self.recompute(force=True)
        elif pid in self.pending:
            self.pending.pop(pid)
            self.bus.explain("Operator rejected proposal %s; staying in %s mode." % (pid, self.mode))

    def republish(self):
        self._last = None
        self.recompute(force=True)

    def on_lead(self):
        self.recompute(force=True)

    # ------------------------------------------------------------------ #
    def awake_edges(self):
        lat = (self.primary or {}).get("profiles", {}).get("latency", [])
        return graphs.critical_edges(lat, self.kb or {}, self.intents)

    def summary_text(self):
        if not self.kb:
            return "no topology yet"
        g = graphs.build_graph(self.kb)
        aw = self.awake_edges()
        return "%d of %d links carry engineered critical flows; best-effort traffic would be packed onto them." % (
            len(aw), g.number_of_edges())

    def recompute(self, force=False):
        if not self.is_leader or not self.kb or not self.primary:
            return
        if self.mode == "peak":
            w = graphs.green_weights(self.kb, self.awake_edges(), self.penalty)
            weights = sorted([a, b, x] for (a, b), x in w.items())
        else:
            weights = None
        sig = (self.mode, str(weights))
        if sig != self._last or force:
            self._last = sig
            self.bus.publish("kb/weights", {"mode": self.mode, "weights": weights}, retain=True)
        # report state computed from the green tree actually published by the routing agent
        if self.primary.get("green_mode") != self.mode:
            return  # routing agent has not caught up yet
        g = graphs.build_graph(self.kb)
        grn = self.primary.get("profiles", {}).get("green", [])
        used = self.awake_edges() | graphs.edges_used_by_entries(grn)
        idle = g.number_of_edges() - len(used & {graphs.ekey(u, v) for u, v in g.edges})
        state = (self.mode, idle, g.number_of_edges())
        if state == getattr(self, "_last_state", None):
            return
        self._last_state = state
        self.bus.event("green_state", mode=self.mode, links=g.number_of_edges(), idle_links=idle)
        self.bus.explain("Green mode '%s': %d of %d inter-switch links carry no traffic and may enter low-power idle." % (
            self.mode, idle, g.number_of_edges()), idle_links=idle)
