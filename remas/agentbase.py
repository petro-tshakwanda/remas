"""Common scaffolding for REMAS agents: bus, active/standby replica, fault injection."""
from __future__ import annotations

import json
import logging
import os
import threading
import time

from .bus import Bus, now_ns
from .ha import Replica

log = logging.getLogger("remas.agent")


class Agent:
    role = "agent"
    replicated = True

    def __init__(self, agent_id: str):
        self.id = agent_id
        topic, payload = Replica.will(self.role, agent_id)
        self.bus = Bus(agent_id, self.role, will_topic=topic, will_payload=payload)
        self.replica = Replica(self.bus, self.role, agent_id, self._lead, self._follow) if self.replicated else None
        self.bus.subscribe("remas/fault/%s" % agent_id, self._on_fault)
        self.bus.subscribe("remas/fault/role/%s" % self.role, self._on_fault_role)
        self._lock = threading.RLock()
        self.bus.on_reconnect(self._republish_if_leader)

    def _republish_if_leader(self):
        if self.is_leader:
            self.bus.event("republish")
            self.republish()

    def republish(self):
        """Re-publish the retained knowledge this role owns (after a broker
        fail-over the new broker starts empty)."""

    # ----------------------------------------------------------------- #
    @property
    def is_leader(self) -> bool:
        return self.replica.leader if self.replica else True

    def _lead(self, _id):
        try:
            self.on_lead()
        except Exception:
            log.exception("on_lead failed")

    def _follow(self):
        self.on_follow()

    def on_lead(self):
        """Called once when this replica becomes the active instance."""

    def on_follow(self):
        """Called when this replica steps down."""

    def setup(self):
        """Register subscriptions here."""

    # ----------------------------------------------------------------- #
    def _on_fault(self, topic, data):
        kind = (data.get("content") or data).get("kind", "crash")
        # runs in the MQTT network thread: crash from a helper thread so the
        # fault_injected event can still be flushed before the process dies
        threading.Thread(target=self._crash, args=(kind,), daemon=True).start()

    def _on_fault_role(self, topic, data):
        # crash only the current leader of the role
        if self.is_leader:
            kind = (data.get("content") or data).get("kind", "crash")
            threading.Thread(target=self._crash, args=(kind,), daemon=True).start()

    def _crash(self, kind):
        ts = now_ns()
        # publish synchronously so the recorder sees the exact crash instant
        info = self.bus.client.publish("remas/event", json.dumps(
            {"type": "fault_injected", "kind": kind, "agent": self.id, "role": self.role,
             "was_leader": self.is_leader, "ts": ts}), qos=1)
        try:
            info.wait_for_publish(timeout=1.0)
        except Exception:
            pass
        if kind == "hang":
            log.warning("simulating hang")
            self.bus.client.loop_stop()  # stops heartbeats & traffic; process stays
            while True:
                time.sleep(3600)
        os._exit(17)

    # ----------------------------------------------------------------- #
    def run(self):
        self.setup()
        self.bus.start()
        if self.replica:
            self.replica.run_heartbeat()
        else:
            self.on_lead()
        self.bus.event("agent_started")
        log.info("%s (%s) running", self.id, self.role)
        while True:
            time.sleep(3600)
