"""Mininet topologies used in the paper.

Every switch sN gets dpid N so that logs, plans and figures use the same ids.
Each builder returns (Topo, meta) where meta lists the expected switch/link
counts and the named host pairs used by the experiments.
"""
from mininet.topo import Topo


class _T(Topo):
    def sw(self, n):
        return self.addSwitch("s%d" % n, dpid="%016x" % n)


def tree(depth=3, fanout=2):
    t = _T()
    cnt = {"s": 0, "h": 0}

    def add(d):
        cnt["s"] += 1
        me = t.sw(cnt["s"])
        for _ in range(fanout):
            if d == 1:
                cnt["h"] += 1
                h = t.addHost("h%d" % cnt["h"], ip="10.0.0.%d/8" % cnt["h"])
                t.addLink(h, me)
            else:
                t.addLink(add(d - 1), me)
        return me

    add(depth)
    n_sw = cnt["s"]
    return t, {"name": "tree%d" % depth, "switches": n_sw, "links": n_sw - 1, "pairs": {}}


def ring(n=8):
    t = _T()
    s = [t.sw(i + 1) for i in range(n)]
    for i in range(n):
        t.addLink(s[i], s[(i + 1) % n])
        h = t.addHost("h%d" % (i + 1), ip="10.0.0.%d/8" % (i + 1))
        t.addLink(h, s[i])
    return t, {"name": "ring%d" % n, "switches": n, "links": n,
               "pairs": {"safety": ("h1", "h%d" % (n // 2 + 1))}}


def fattree(k=4):
    t = _T()
    pods, half = k, k // 2
    core = [t.sw(i + 1) for i in range((k // 2) ** 2)]
    nid = len(core)
    hid = 0
    links = 0
    for p in range(pods):
        aggs = []
        for a in range(half):
            nid += 1
            aggs.append(t.sw(nid))
            for c in range(half):
                t.addLink(aggs[-1], core[a * half + c])
                links += 1
        for e in range(half):
            nid += 1
            edge = t.sw(nid)
            for ag in aggs:
                t.addLink(edge, ag)
                links += 1
            for _ in range(half):
                hid += 1
                h = t.addHost("h%d" % hid, ip="10.0.%d.%d/8" % (hid // 250, hid % 250 + 1))
                t.addLink(h, edge)
    return t, {"name": "fattree%d" % k, "switches": nid, "links": links,
               "pairs": {"safety": ("h1", "h%d" % hid)}}


def factory():
    """Smart-factory + substation edge case study (13 switches, 20 links, 18 hosts)."""
    t = _T()
    S = {i: t.sw(i) for i in range(1, 14)}
    links = [
        # plant backbone: ring of four core switches with one chord
        (1, 2), (2, 3), (3, 4), (4, 1), (1, 3),
        # production cells A, B, C: two cell switches each, dual-homed (ladder)
        (5, 6), (5, 1), (6, 2),
        (7, 8), (7, 2), (8, 3),
        (9, 10), (9, 3), (10, 4),
        # substation bay (11) and PV/BESS bay (12): energy segment
        (11, 4), (11, 1), (12, 11), (12, 4),
        # edge data centre (13): digital twin, HMI, EMS, MES
        (13, 1), (13, 3),
    ]
    for a, b in links:
        t.addLink(S[a], S[b])
    hosts = [
        ("estopA", 5), ("plcA", 5), ("robotA", 6),
        ("estopB", 7), ("robotB", 8), ("camB", 8),
        ("plcC", 9), ("robotC", 10), ("camC", 10),
        ("ied1", 11), ("meter1", 11),
        ("pvinv", 12), ("bess", 12),
        ("dtwin", 13), ("hmi", 13), ("ems", 13), ("mes", 13), ("hist", 13),
    ]
    for i, (name, sw) in enumerate(hosts, start=1):
        h = t.addHost(name, ip="10.0.0.%d/8" % i)
        t.addLink(h, S[sw])
    return t, {"name": "factory", "switches": 13, "links": len(links), "pairs": {
        "safety": ("hmi", "robotC"),       # operator remote protective stop across the plant
        "safety_local": ("estopA", "robotA"),
        "control": ("ems", "pvinv"),       # EMS set-point to PV inverter (demand response)
        "telemetry": ("robotB", "dtwin"),  # digital-twin synchronisation
        "bulk": ("mes", "camC"),           # best-effort bulk flow sharing the safety path
    }}


TOPOS = {
    "tree1": lambda: tree(1, 2), "tree2": lambda: tree(2, 2), "tree3": lambda: tree(3, 2),
    "ring8": lambda: ring(8), "ring16": lambda: ring(16),
    "fattree4": lambda: fattree(4), "factory": factory,
    # larger instances, used only by the analytical scaling study
    "ring32": lambda: ring(32), "ring64": lambda: ring(64),
    "fattree6": lambda: fattree(6), "fattree8": lambda: fattree(8),
}


def kb_like(name):
    """Offline KB (same format as kb/topology) for the analytical model evaluation.
    Ports are numbered in link-insertion order, as Mininet does."""
    topo, meta = TOPOS[name]()
    ports, links, hosts = {}, [], []
    dp = lambda n: int(n[1:]) if n.startswith("s") and n[1:].isdigit() else None
    for i, (a, b) in enumerate(topo.links()):
        for n in (a, b):
            ports[n] = ports.get(n, 0) + 1
        pa, pb = ports[a], ports[b]
        if topo.isSwitch(a) and topo.isSwitch(b):
            links.append({"src": dp(a), "src_port": pa, "dst": dp(b), "dst_port": pb})
            links.append({"src": dp(b), "src_port": pb, "dst": dp(a), "dst_port": pa})
        else:
            h, s, ps = (a, b, pb) if not topo.isSwitch(a) else (b, a, pa)
            hosts.append({"mac": h, "ip": topo.nodeInfo(h)["ip"].split("/")[0], "dpid": dp(s), "port": ps, "name": h})
    sws = sorted(dp(s) for s in topo.switches())
    return {"version": 1, "switches": sws, "links": links, "hosts": hosts}, meta
