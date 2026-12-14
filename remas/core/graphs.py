"""Pure graph logic for REMAS (no I/O).  Everything here is deterministic so the
same functions are used by the live agents *and* by the offline model
evaluation (analysis/model_eval.py) that produces the analytical results.

Knowledge-base (KB) format, published by the topology-learning microservice:
{
  "version": int,
  "switches": [dpid, ...],
  "links": [{"src": dpid, "src_port": p, "dst": dpid, "dst_port": q}, ...],
  "hosts": [{"mac": str, "ip": str, "dpid": dpid, "port": p}, ...]
}
"""
from __future__ import annotations

import itertools
from typing import Dict, Iterable, List, Optional, Tuple

import networkx as nx

Edge = Tuple[int, int]


def ekey(u: int, v: int) -> Edge:
    return (u, v) if u < v else (v, u)


# --------------------------------------------------------------------------- #
# Graph construction
# --------------------------------------------------------------------------- #
def build_graph(kb: dict) -> nx.Graph:
    """Undirected switch graph; edge attribute 'ports' = {u: port_on_u, v: port_on_v}."""
    g = nx.Graph()
    for s in kb.get("switches", []):
        g.add_node(int(s))
    for l in kb.get("links", []):
        u, v = int(l["src"]), int(l["dst"])
        if u == v or u not in g or v not in g:
            continue
        if g.has_edge(u, v):
            # keep the lowest port pair deterministically (parallel links ignored)
            continue
        g.add_edge(u, v, ports={u: int(l["src_port"]), v: int(l["dst_port"])})
    return g


def hosts_by_switch(kb: dict) -> Dict[int, List[dict]]:
    out: Dict[int, List[dict]] = {}
    for h in kb.get("hosts", []):
        out.setdefault(int(h["dpid"]), []).append(h)
    for v in out.values():
        v.sort(key=lambda h: h["ip"])
    return out


def port(g: nx.Graph, u: int, v: int) -> int:
    return g.edges[u, v]["ports"][u]


# --------------------------------------------------------------------------- #
# Shortest-path trees (deterministic tie-breaking: smallest neighbour dpid)
# --------------------------------------------------------------------------- #
def next_hops_to(g: nx.Graph, root: int, weights: Optional[Dict[Edge, float]] = None) -> Dict[int, int]:
    """For every switch u != root reachable from root, the next hop towards root."""
    if root not in g:
        return {}

    def w(u, v, _d):
        return 1.0 if not weights else float(weights.get(ekey(u, v), 1.0))

    dist = nx.single_source_dijkstra_path_length(g, root, weight=w)
    nh: Dict[int, int] = {}
    for u in sorted(dist):
        if u == root:
            continue
        best = None
        for v in sorted(g.neighbors(u)):
            if v in dist and abs(dist[v] + w(u, v, None) - dist[u]) < 1e-9:
                best = v
                break
        if best is not None:
            nh[u] = best
    return nh


def tree_path(nh: Dict[int, int], src: int, root: int, limit: int = 4096) -> List[int]:
    path = [src]
    cur = src
    while cur != root:
        if cur not in nh or len(path) > limit:
            return []
        cur = nh[cur]
        path.append(cur)
    return path


# --------------------------------------------------------------------------- #
# Primary plan (routing agent)
# --------------------------------------------------------------------------- #
def primary_entries(kb: dict, weights: Optional[Dict[Edge, float]] = None) -> List[dict]:
    """One entry per (switch, destination host): where to send packets for that host."""
    g = build_graph(kb)
    hbs = hosts_by_switch(kb)
    entries = []
    for a in sorted(hbs):
        if a not in g:
            continue
        nh = next_hops_to(g, a, weights)
        for h in hbs[a]:
            entries.append({"dpid": a, "dst_ip": h["ip"], "out_port": int(h["port"]), "nh": None, "egress": a,
                            "depth": 0})
            for u, v in sorted(nh.items()):
                entries.append({"dpid": u, "dst_ip": h["ip"], "out_port": port(g, u, v), "nh": v, "egress": a,
                                "depth": len(tree_path(nh, u, a)) - 1})
    return entries


# --------------------------------------------------------------------------- #
# Protection plan (resilience agent): tag-based local fast-reroute detours
# --------------------------------------------------------------------------- #
def detour_path(g: nx.Graph, u: int, nh: int, egress: int) -> List[int]:
    """Shortest path u -> egress that avoids the protected edge (u, nh)."""
    if not g.has_edge(u, nh):
        return []
    data = g.edges[u, nh]
    g.remove_edge(u, nh)
    try:
        p = nx.shortest_path(g, u, egress)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        p = []
    finally:
        g.add_edge(u, nh, **data)
    return p


class TagAllocator:
    """Stable VLAN-id / group-id allocator (1..4000).

    * a key keeps its id across re-computations (no rule churn);
    * new ids are taken round-robin from a cursor, so an id released by a
      topology change is not handed to another detour while packets may
      still carry it (no tag aliasing during a transition).
    """

    CURSOR = "__cursor__"

    def __init__(self, existing: Optional[Dict[str, int]] = None):
        self.map: Dict[str, int] = dict(existing or {})
        self.cursor = int(self.map.pop(self.CURSOR, max(self.map.values(), default=0)))

    def get(self, key: str) -> int:
        if key in self.map:
            return self.map[key]
        used = set(self.map.values())
        for step in range(1, 4001):
            i = (self.cursor + step - 1) % 4000 + 1
            if i not in used:
                self.map[key] = i
                self.cursor = i
                return i
        raise RuntimeError("tag space exhausted")

    def retain(self, keys: Iterable[str]):
        keys = set(keys)
        self.map = {k: v for k, v in self.map.items() if k in keys}

    def export(self) -> Dict[str, int]:
        d = dict(self.map)
        d[self.CURSOR] = self.cursor
        return d


def _path_avoiding(g: nx.Graph, src: int, dst: int, edge=None, node=None) -> List[int]:
    """Shortest path src -> dst in G minus one edge and/or one node ([] if none)."""
    h = g
    if edge is not None or node is not None:
        h = g.copy()
        if edge is not None and h.has_edge(*edge):
            h.remove_edge(*edge)
        if node is not None and node in h:
            h.remove_node(node)
    try:
        return nx.shortest_path(h, src, dst)
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return []


MODES = ("dest", "link", "node")


def protection_plan(kb: dict, protected_classes: Dict[str, int], alloc: Optional[TagAllocator] = None,
                    mode: str = "node") -> dict:
    """Fast-failover groups and VLAN-tagged backup paths for the protected classes.

    mode
      dest : per-destination detour u ~> egress a avoiding link (u, n_a(u)); one tag
             per (u, a, class); popped at a and delivered to the host.
      link : facility link bypass u ~> v avoiding link (u, v), shared by every
             destination whose next hop at u is v; popped at v, which then
             forwards on its own tree (table 1).
      node : next-next-hop bypass u ~> w avoiding NODE v = n_a(u), merged at
             w = n_a(v); shared by destinations with the same (v, w).  Falls back
             to the link bypass where v is the egress or no such path exists.
    Returns
      groups  : one FF group per bypass key and class
      assign  : (switch, egress, class) -> group id, used by the flow builder
      tagrules: table-0 rules {dpid, vid, action: fwd|pop_goto|pop_out, out_port, dst_ip}
      unprotected, alloc
    """
    if mode not in MODES:
        raise ValueError("unknown protection mode %r" % mode)
    alloc = alloc or TagAllocator()
    g = build_graph(kb)
    hbs = hosts_by_switch(kb)
    groups, assign, tagrules, unprot, keys = {}, [], [], [], []
    seen_rule = set()

    def add_rule(r):
        k = (r["dpid"], r["vid"], r.get("dst_ip"))
        if k not in seen_rule:
            seen_rule.add(k)
            tagrules.append(r)

    for a in sorted(hbs):
        if a not in g:
            continue
        nh = next_hops_to(g, a)
        for u in sorted(nh):
            v = nh[u]
            w = nh.get(v) if v != a else None
            # choose the backup path and where it merges back
            kind, path, merge = None, [], None
            if mode == "dest":
                path = _path_avoiding(g, u, a, edge=(u, v))
                kind, merge = "dest", a
            else:
                if mode == "node" and w is not None:
                    path = _path_avoiding(g, u, w, node=v)
                    kind, merge = "node", w
                if not path:
                    path = _path_avoiding(g, u, v, edge=(u, v))
                    kind, merge = "link", v
            if len(path) < 2:
                for cls in protected_classes:
                    unprot.append({"dpid": u, "egress": a, "cls": cls,
                                   "reason": "no alternative path avoiding link %d-%d" % (u, v)})
                continue
            for cls, q in sorted(protected_classes.items()):
                if kind == "dest":
                    key = "d|%d|%d|%s" % (u, a, cls)
                elif kind == "node":
                    key = "n|%d|%d|%d|%s" % (u, v, w, cls)
                else:
                    key = "l|%d|%d|%s" % (u, v, cls)
                tag = alloc.get(key)
                keys.append(key)
                assign.append({"dpid": u, "egress": a, "cls": cls, "gid": tag})
                if key not in groups:
                    groups[key] = {"dpid": u, "gid": tag, "vid": tag, "cls": cls, "queue": q, "kind": kind,
                                   "primary_port": port(g, u, v), "backup_port": port(g, u, path[1]),
                                   "protects": [u, v], "merge": merge, "detour": path, "egress": a}
                    for i in range(1, len(path) - 1):
                        add_rule({"dpid": path[i], "vid": tag, "queue": q, "action": "fwd",
                                  "out_port": port(g, path[i], path[i + 1]), "dst_ip": None,
                                  "depth": len(path) - 1 - i})
                    if kind != "dest":
                        add_rule({"dpid": merge, "vid": tag, "queue": q, "action": "pop_goto",
                                  "out_port": None, "dst_ip": None, "depth": 0})
                if kind == "dest":
                    for h in hbs[a]:
                        add_rule({"dpid": a, "vid": tag, "queue": q, "action": "pop_out",
                                  "out_port": int(h["port"]), "dst_ip": h["ip"], "depth": 0})
    alloc.retain(keys)
    return {"mode": mode, "groups": list(groups.values()), "assign": assign, "tagrules": tagrules,
            "unprotected": unprot, "alloc": alloc.export()}


# --------------------------------------------------------------------------- #
# Data-plane simulator (used by tests and by the analytical evaluation)
# --------------------------------------------------------------------------- #
class DataPlane:
    """Forwards one packet through primary rules (table 1), FF groups and
    tag rules (table 0) under a given set of failed links and switches."""

    def __init__(self, kb: dict, plan: dict, cls: str = "safety"):
        self.kb, self.cls = kb, cls
        self.g = build_graph(kb)
        self.prim = {(e["dpid"], e["dst_ip"]): e for e in primary_entries(kb)}
        gid = {gr["gid"]: gr for gr in plan.get("groups", [])}
        self.assign = {(x["dpid"], x["egress"]): gid[x["gid"]] for x in plan.get("assign", []) if x["cls"] == cls}
        self.rules = {(r["dpid"], r["vid"], r.get("dst_ip")): r for r in plan.get("tagrules", [])}
        self.p2n = {}
        for u, v in self.g.edges:
            self.p2n[(u, port(self.g, u, v))] = v
            self.p2n[(v, port(self.g, v, u))] = u
        self.hosts = {h["ip"]: h for h in kb.get("hosts", [])}

    def deliver(self, src_sw: int, dst_ip: str, failed_edges=(), failed_nodes=(), limit: int = 64):
        fe = {ekey(*e) for e in failed_edges}
        fn = set(failed_nodes)
        egress = int(self.hosts[dst_ip]["dpid"])
        if src_sw in fn or egress in fn:
            return None  # not a protectable situation

        def alive(u, p):
            v = self.p2n.get((u, p))
            return v is not None and ekey(u, v) not in fe and v not in fn

        cur, tag, hops = src_sw, None, 0
        while hops < limit:
            if tag is not None:
                r = self.rules.get((cur, tag, None)) or self.rules.get((cur, tag, dst_ip))
                if r is None:
                    return False
                if r["action"] == "pop_out":
                    self.hops = hops
                    return cur == egress
                if r["action"] == "pop_goto":
                    tag = None
                    continue
                if not alive(cur, r["out_port"]):
                    return False
                cur = self.p2n[(cur, r["out_port"])]
                hops += 1
                continue
            e = self.prim.get((cur, dst_ip))
            if e is None:
                return False
            if e["nh"] is None:
                self.hops = hops
                return True
            out = e["out_port"]
            if not alive(cur, out):
                gr = self.assign.get((cur, egress))
                if gr is None or gr["primary_port"] != out or not alive(cur, gr["backup_port"]):
                    return False
                out, tag = gr["backup_port"], gr["vid"]
            cur = self.p2n[(cur, out)]
            hops += 1
        return False  # forwarding loop


# --------------------------------------------------------------------------- #
# Loop-free alternates (RFC 5286) - used only as an analytical comparison
# --------------------------------------------------------------------------- #
def lfa_coverage(kb: dict) -> Tuple[int, int]:
    g = build_graph(kb)
    hbs = hosts_by_switch(kb)
    dist = dict(nx.all_pairs_shortest_path_length(g))
    tot = cov = 0
    for a in sorted(hbs):
        if a not in g:
            continue
        nh = next_hops_to(g, a)
        for u, v in nh.items():
            tot += 1
            for n in g.neighbors(u):
                if n == v or a not in dist.get(n, {}):
                    continue
                if dist[n][a] < dist[n][u] + dist[u][a]:
                    cov += 1
                    break
    return cov, tot


# --------------------------------------------------------------------------- #
# Green (energy-aware) weights for best-effort traffic
# --------------------------------------------------------------------------- #
def green_weights(kb: dict, keep_awake: Iterable[Edge], penalty: float = 4.0) -> Dict[Edge, float]:
    """Edges already awake for critical traffic cost 1; every other edge costs 1+penalty.
    Best-effort traffic is thereby concentrated on links that cannot sleep anyway."""
    g = build_graph(kb)
    awake = {ekey(*e) for e in keep_awake}
    return {ekey(u, v): (1.0 if ekey(u, v) in awake else 1.0 + penalty) for u, v in g.edges}


def edges_used_by_entries(entries: List[dict]) -> set:
    return {ekey(e["dpid"], e["nh"]) for e in entries if e.get("nh") is not None}


def edges_used_by_protection(plan: dict) -> set:
    out = set()
    for gr in plan.get("groups", []):
        dp = gr["detour"]
        out |= {ekey(dp[i], dp[i + 1]) for i in range(len(dp) - 1)}
    return out


def path_from_entries(entries: List[dict], kb: dict, src_ip: str, dst_ip: str) -> List[int]:
    """Switch path src->dst following the next hops of a routing profile."""
    hosts = {h["ip"]: h for h in kb.get("hosts", [])}
    if src_ip not in hosts or dst_ip not in hosts:
        return []
    nh = {e["dpid"]: e["nh"] for e in entries if e["dst_ip"] == dst_ip}
    cur, egress = int(hosts[src_ip]["dpid"]), int(hosts[dst_ip]["dpid"])
    path = [cur]
    while cur != egress and len(path) < 4096:
        cur = nh.get(cur)
        if cur is None:
            return []
        path.append(cur)
    return path


def critical_edges(entries: List[dict], kb: dict, intents: dict) -> set:
    """Edges that carry engineered critical traffic: the latency paths of every
    endpoint pair declared in a non-best-effort class.  A class without
    'endpoints' is assumed to reach every destination (all latency trees)."""
    out = set()
    for c in (intents or {}).get("classes", []):
        if c.get("name") == "best_effort":
            continue
        eps = c.get("endpoints")
        if not eps:
            return edges_used_by_entries(entries)
        for src, dst in eps:
            p = path_from_entries(entries, kb, src, dst)
            out |= {ekey(p[i], p[i + 1]) for i in range(len(p) - 1)}
    return out


def hop_count(nh: Dict[int, int], src: int, root: int) -> int:
    p = tree_path(nh, src, root)
    return len(p) - 1 if p else -1


def pairs(items):
    return itertools.permutations(items, 2)
