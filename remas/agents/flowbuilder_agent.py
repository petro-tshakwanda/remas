"""Flow-builder agent: the only agent that writes to the switches.

It merges the routing plan (plan/primary), the protection plan
(plan/protection) and the operator intents (kb/intents) into a *desired*
OpenFlow state, diffs it against the state it believes is installed, and
pushes only the difference to the switches (reconciliation loop), through
the emitter's bulk endpoint (default) or Ryu's per-rule ofctl_rest API.

Pipeline: table 0 holds the emitter's learning rules and the tag rules of
backup paths (priority 200); table 1 holds one rule per (switch, destination,
class) and points protected classes at fast-failover groups.

High availability (REMAS_HA_MODE):
  warm : standby replicas compute the same desired state and track the digest
         the leader reports after each apply; on take-over there is normally
         nothing to re-install.
  cold : a new leader knows nothing; it reads the switches' groups and flows
         and re-synchronises the whole state before resuming.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time

from ..agentbase import Agent
from ..ofctl import REMAS_COOKIE, OfCtl

log = logging.getLogger("remas.flowbuilder")

TAG_PRIO = 200   # table-0 rules of tagged backup paths


def _m(d):
    return json.dumps(d, sort_keys=True)


def canonical_match(m: dict) -> dict:
    """Normalise a match returned by ofctl_rest so it can be compared with ours."""
    out = {}
    names = {"dl_type": "eth_type", "nw_dst": "ipv4_dst", "nw_src": "ipv4_src", "nw_proto": "ip_proto",
             "dl_vlan": "vlan_vid"}
    for k, v in m.items():
        out[names.get(k, k)] = v
    if "tp_dst" in out:
        out["udp_dst" if int(out.get("ip_proto", 17)) == 17 else "tcp_dst"] = int(out.pop("tp_dst"))
    if "tp_src" in out:
        out["udp_src" if int(out.get("ip_proto", 17)) == 17 else "tcp_src"] = int(out.pop("tp_src"))
    if "vlan_vid" in out:
        v = str(out["vlan_vid"])
        out["vlan_vid"] = (int(v, 16) & 0xFFF) if v.startswith("0x") else int(v) & 0xFFF
    for k in ("eth_type", "ip_proto"):
        if k in out:
            out[k] = int(out[k])
    return out


class FlowBuilder(Agent):
    role = "flowbuilder"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.ofctl = OfCtl()
        self.qos = os.environ.get("REMAS_QOS", "0") in ("1", "true", "yes")
        self.ha_mode = os.environ.get("REMAS_HA_MODE", "warm")
        self.primary = self.protection = self.intents = None
        self.installed_flows = {}   # (dpid, table, prio, match_json) -> actions
        self.installed_groups = {}  # (dpid, gid) -> group body (None = unknown content)
        self.leader_digest = None
        self.synced = False

    def setup(self):
        self.bus.subscribe("plan/primary", self.on_primary)
        self.bus.subscribe("plan/protection", self.on_protection)
        self.bus.subscribe("kb/intents", self.on_intents)
        self.bus.subscribe("sdn/event/switch_enter", self.on_switch_enter)
        self.bus.subscribe("kb/event_source", self.on_source)
        self.source = None
        # retained digest of the leader's last applied state (warm standby)
        self.bus.subscribe("remas/fb/digest", self.on_digest)

    def on_source(self, t, d):
        self.source = (d.get("content") or {}).get("id")

    def on_switch_enter(self, t, d):
        """A switch (re)connected to one of the controllers.  It may have kept
        its tables (another controller stayed connected) or lost them (switch
        restart): ask it, and reconcile from what it really holds."""
        if self.source is not None and d.get("sender") != self.source:
            return  # same event from the non-active controller
        dpid = int((d.get("content") or {}).get("dpid", -1))
        if not self.is_leader:
            with self._lock:
                self.installed_flows = {k: v for k, v in self.installed_flows.items() if k[0] != dpid}
                self.installed_groups = {k: v for k, v in self.installed_groups.items() if k[0] != dpid}
            return
        with self._lock:
            self.sync_switch(dpid)
        self.reconcile("switch_enter")

    def sync_switch(self, dpid):
        """Replace our belief about one switch by what it reports (None = present, content unknown)."""
        self.installed_flows = {k: v for k, v in self.installed_flows.items() if k[0] != dpid}
        self.installed_groups = {k: v for k, v in self.installed_groups.items() if k[0] != dpid}
        try:
            for g in self.ofctl.groupdesc(dpid):
                self.installed_groups[(dpid, int(g["group_id"]))] = None
            for f in self.ofctl.flows(dpid):
                m = canonical_match(f.get("match", {}))
                self.installed_flows[(dpid, int(f.get("table_id", 1)), int(f["priority"]), _m(m))] = None
        except Exception as e:
            log.warning("switch %s sync failed: %s", dpid, e)

    # ------------------------------------------------------------------ #
    def on_primary(self, t, d):
        self.primary = d.get("content")
        self.check_warm()
        self.reconcile("primary")

    def on_protection(self, t, d):
        self.protection = d.get("content")
        self.check_warm()
        self.reconcile("protection")

    def on_intents(self, t, d):
        self.intents = d.get("content")
        self.check_warm()
        self.reconcile("intents")

    def on_digest(self, t, d):
        c = d.get("content") or {}
        if d.get("sender") != self.id:
            self.leader_digest = c.get("digest")
            self.check_warm()

    def check_warm(self):
        """Warm standby: adopt our own desired state as 'installed' when it
        matches the digest that the leader reported for what it applied."""
        if self.is_leader or self.ha_mode != "warm" or not self.leader_digest:
            return
        fl, gr = self.desired()
        if fl and self.digest(fl, gr) == self.leader_digest:
            self.installed_flows, self.installed_groups = fl, gr
            self.synced = True
        else:
            self.synced = False

    def republish(self):
        if self.installed_flows:
            self.bus.publish("remas/fb/digest", {"digest": self.digest(self.installed_flows, self.installed_groups)},
                             retain=True)

    def on_lead(self):
        t0 = time.perf_counter()
        if not (self.ha_mode == "warm" and self.synced):
            self.cold_sync()
        self.bus.event("fb_takeover_ready", ha_mode=self.ha_mode, warm=self.synced and self.ha_mode == "warm",
                       ms=(time.perf_counter() - t0) * 1e3)
        self.reconcile("lead")

    # ------------------------------------------------------------------ #
    def classes(self):
        return (self.intents or {}).get("classes", [])

    def desired(self):
        flows, groups = {}, {}
        depth = self._depth = {}
        if not self.primary or self.intents is None:
            return flows, groups
        prot = self.protection or {}
        # The latest protection plan is used even if it was computed for an older
        # KB: a group is only referenced when its primary port equals the
        # current next hop (checked below), and stale backup paths are harmless
        # until replaced.  This avoids rewriting every protected flow twice
        # after each topology change.
        gid = {}
        for g in prot.get("groups", []):
            gid[g["gid"]] = g
            q = g["queue"] if self.qos else 0
            setq = [{"type": "SET_QUEUE", "queue_id": q}] if q else []
            groups[(g["dpid"], g["gid"])] = {"type": "FF", "buckets": [
                {"watch_port": g["primary_port"], "actions": setq + [{"type": "OUTPUT", "port": g["primary_port"]}]},
                {"watch_port": g["backup_port"], "actions": setq + [
                    {"type": "PUSH_VLAN", "ethertype": 0x8100},
                    {"type": "SET_FIELD", "field": "vlan_vid", "value": 0x1000 | g["vid"]},
                    {"type": "OUTPUT", "port": g["backup_port"]}]}]}
        gmap = {(x["dpid"], x["egress"], x["cls"]): gid[x["gid"]] for x in prot.get("assign", []) if x["gid"] in gid}
        for r in prot.get("tagrules", []):
            m = {"vlan_vid": r["vid"]}
            q = r["queue"] if self.qos else 0
            setq = [{"type": "SET_QUEUE", "queue_id": q}] if q else []
            if r["action"] == "fwd":
                acts = setq + [{"type": "OUTPUT", "port": r["out_port"]}]
            elif r["action"] == "pop_goto":
                acts = [{"type": "POP_VLAN"}, {"type": "GOTO_TABLE", "table_id": 1}]
            else:  # pop_out (per-destination mode)
                m.update({"eth_type": 0x0800, "ipv4_dst": r["dst_ip"]})
                acts = [{"type": "POP_VLAN"}] + setq + [{"type": "OUTPUT", "port": r["out_port"]}]
            key = (r["dpid"], 0, TAG_PRIO, _m(m))
            flows[key] = acts
            depth[key] = r.get("depth", 0)
        profiles = self.primary.get("profiles", {})
        for c in self.classes():
            entries = profiles.get(c.get("profile", "latency"), [])
            q = int(c.get("queue", 0)) if self.qos else 0
            for e in entries:
                m = {"eth_type": 0x0800, "ipv4_dst": e["dst_ip"]}
                m.update(c.get("match", {}))
                g = gmap.get((e["dpid"], e["egress"], c["name"])) if c.get("protect") else None
                if g is not None and g["primary_port"] == e["out_port"]:
                    acts = [{"type": "GROUP", "group_id": g["gid"]}]
                else:
                    acts = ([{"type": "SET_QUEUE", "queue_id": q}] if q else []) + [{"type": "OUTPUT", "port": e["out_port"]}]
                key = (e["dpid"], 1, int(c.get("priority", 20)), _m(m))
                flows[key] = acts
                depth[key] = e.get("depth", 0)
        return flows, groups

    @staticmethod
    def digest(flows, groups):
        h = hashlib.sha1()
        h.update(json.dumps(sorted((list(k), v) for k, v in flows.items())).encode())
        h.update(json.dumps(sorted((list(k), v) for k, v in groups.items())).encode())
        return h.hexdigest()

    def ordered(self, ops):
        """Loop-free update order: rules closest to the destination first
        (wave k = switches k hops from the egress on the new tree), so a switch
        never points at a neighbour that still forwards back (no micro-loops)."""
        fails = 0
        for d in sorted({k for k, _ in ops}):
            fails += self.ofctl.apply([op for k, op in ops if k == d])
        return fails

    # ------------------------------------------------------------------ #
    def cold_sync(self):
        """Learn what is really installed on the switches (cold take-over)."""
        self.installed_flows, self.installed_groups = {}, {}
        try:
            for dpid in self.ofctl.switches():
                self.sync_switch(dpid)
        except Exception as e:
            log.warning("cold sync failed: %s", e)
        self.synced = True

    def reconcile(self, why):
        """Request a reconciliation.  Requests are coalesced: while one pass runs,
        any number of new triggers result in exactly one further pass, so a burst
        of events never builds a backlog of stale passes."""
        if not self.is_leader:
            return
        self._why = why
        if not getattr(self, "_loop_started", False):
            self._loop_started = True
            self._dirty = threading.Event()
            threading.Thread(target=self._reconcile_loop, daemon=True, name="reconcile").start()
        self._dirty.set()

    def _reconcile_loop(self):
        while True:
            self._dirty.wait()
            self._dirty.clear()
            if self.is_leader:
                try:
                    self._reconcile_now(getattr(self, "_why", "?"))
                except Exception:
                    log.exception("reconcile failed")

    def _reconcile_now(self, why):
        with self._lock:
            t0 = time.perf_counter()
            # never combine a protection plan with an OLDER routing plan: the old
            # next hops may point into the failed link and would override the
            # fast-failover groups.  Wait for the matching routing plan instead.
            pk = (self.protection or {}).get("kb_ts") or 0
            rk = (self.primary or {}).get("kb_ts") or 0
            if pk > rk:
                return
            flows, groups = self.desired()
            if not flows and not groups:
                return
            g_add, g_mod, g_del, f_fix, f_tag, f_add, f_del = [], [], [], [], [], [], []
            for (dpid, gid), body in groups.items():
                cur = self.installed_groups.get((dpid, gid), "absent")
                if cur == "absent":
                    g_add.append({"kind": "group_add", "body": dict(body, dpid=dpid, group_id=gid)})
                elif cur != body:
                    g_mod.append({"kind": "group_mod", "body": dict(body, dpid=dpid, group_id=gid)})
            for key, acts in flows.items():
                if self.installed_flows.get(key, "absent") != acts:
                    dpid, table, prio, mj = key
                    op = (self._depth.get(key, 0), {"kind": "flow_add", "body": {
                        "dpid": dpid, "table_id": table, "cookie": REMAS_COOKIE, "priority": prio,
                        "match": json.loads(mj), "actions": acts, "idle_timeout": 0, "hard_timeout": 0}})
                    if table == 0:
                        f_tag.append(op)
                    elif acts[-1]["type"] == "OUTPUT":
                        f_fix.append(op)  # plain re-routes: repair first
                    else:
                        f_add.append(op)
            for key in self.installed_flows:
                if key not in flows:
                    dpid, table, prio, mj = key
                    f_del.append({"kind": "flow_del", "body": {"dpid": dpid, "table_id": table, "priority": prio,
                                                               "match": json.loads(mj)}})
            for (dpid, gid) in self.installed_groups:
                if (dpid, gid) not in groups:
                    g_del.append({"kind": "group_del", "body": {"dpid": dpid, "group_id": gid}})
            fails = 0
            # order: plain re-routes (repairs) first, then backup paths and
            # groups (make-before-break), then group-based flows, deletions last
            fails += self.ordered(f_fix)
            if f_fix:
                self.bus.event("fb_repaired", calls=len(f_fix), ms=(time.perf_counter() - t0) * 1e3,
                               kb_version=(self.primary or {}).get("kb_version"), southbound=self.ofctl.mode)
            fails += self.ordered(f_tag)
            fails += self.ofctl.apply(g_add + g_mod)
            fails += self.ordered(f_add)
            fails += self.ofctl.apply(f_del)
            fails += self.ofctl.apply(g_del)
            self.installed_flows, self.installed_groups = flows, groups
            dg = self.digest(flows, groups)
            ms = (time.perf_counter() - t0) * 1e3
            n = sum(map(len, (f_fix, f_tag, g_add, g_mod, f_add, f_del, g_del)))
            self.bus.publish("remas/fb/digest", {"digest": dg}, retain=True)
            self.bus.event("fb_applied", why=why, calls=n, failures=fails, ms=ms, digest=dg, southbound=self.ofctl.mode,
                           flows=len(flows), groups=len(groups), kb_version=(self.primary or {}).get("kb_version"),
                           protected=bool(groups))
            if n:
                log.info("applied %d changes (%s) in %.1f ms", n, why, ms)
