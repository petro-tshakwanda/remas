"""Active/standby replication for any REMAS agent role.

* Every replica publishes a heartbeat on remas/hb/<role>/<id> every HB_MS.
* MQTT Last-Will on the same topic gives near-instant crash detection when the
  process dies (the broker sees the TCP session close).
* Leadership is non-preemptive: a live leader keeps its role; if no live leader
  exists, the alive replica with the lowest id takes over.  If two leaders are
  ever observed, the higher id steps down.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Optional

from .bus import Bus, now_ns

log = logging.getLogger("remas.ha")


class Replica:
    def __init__(self, bus: Bus, role: str, agent_id: str,
                 on_lead: Callable[[str], None], on_follow: Optional[Callable[[], None]] = None):
        self.bus, self.role, self.id = bus, role, agent_id
        self.on_lead, self.on_follow = on_lead, on_follow
        self.hb_ms = int(os.environ.get("REMAS_HB_MS", "50"))
        self.miss = int(os.environ.get("REMAS_HB_MISS", "3"))
        self.peers: Dict[str, dict] = {}  # id -> {"last": ns, "leader": bool}
        self.leader = False
        self._lock = threading.Lock()
        self._started = now_ns()
        bus.subscribe("remas/hb/%s/+" % role, self._on_hb)
        bus.on_reconnect(self._after_reconnect)

    def _after_reconnect(self):
        """After a broker fail-over: forget peers and wait one grace period
        before any standby may claim leadership (the leader keeps its role)."""
        with self._lock:
            self.peers = {}
            if not self.leader:
                self._started = now_ns()

    @staticmethod
    def will(role: str, agent_id: str):
        return "remas/hb/%s/%s" % (role, agent_id), {"id": agent_id, "dead": True}

    def _on_hb(self, topic: str, data: dict):
        pid = data.get("id")
        if not pid or pid == self.id:
            return
        with self._lock:
            if data.get("dead"):
                was_leader = self.peers.get(pid, {}).get("leader", False)
                self.peers.pop(pid, None)
                self.bus.event("peer_dead", peer=pid, via="lwt", peer_was_leader=was_leader)
            else:
                self.peers[pid] = {"last": now_ns(), "leader": bool(data.get("leader"))}
        self._evaluate()

    def _alive(self):
        limit = now_ns() - self.hb_ms * self.miss * 1_000_000
        dead = [p for p, s in self.peers.items() if s["last"] < limit]
        for p in dead:
            was_leader = self.peers[p]["leader"]
            del self.peers[p]
            self.bus.event("peer_dead", peer=p, via="timeout", peer_was_leader=was_leader)
        return self.peers

    def _evaluate(self):
        with self._lock:
            # grace period: learn peers before claiming leadership
            if now_ns() - self._started < 2 * self.hb_ms * self.miss * 1_000_000:
                return
            alive = self._alive()
            leaders = sorted([p for p, s in alive.items() if s["leader"]])
            if self.leader:
                if leaders and leaders[0] < self.id:  # split brain -> lower id wins
                    self.leader = False
                    step_down = True
                else:
                    return
            else:
                step_down = False
                if leaders:
                    return
                if any(p < self.id for p in alive):
                    return
                self.leader = True
        if step_down:
            self.bus.event("lost_leader")
            if self.on_follow:
                self.on_follow()
        else:
            self.bus.event("became_leader")
            log.info("%s became leader of %s", self.id, self.role)
            threading.Thread(target=self.on_lead, args=(self.id,), daemon=True).start()

    def run_heartbeat(self):
        topic = "remas/hb/%s/%s" % (self.role, self.id)

        def loop():
            while True:
                self.bus.publish_raw(topic, {"id": self.id, "leader": self.leader, "ts": now_ns()}, qos=0)
                self._evaluate()
                time.sleep(self.hb_ms / 1000.0)

        threading.Thread(target=loop, daemon=True, name="hb").start()
