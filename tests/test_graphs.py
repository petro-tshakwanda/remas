"""Exhaustive checks of the REMAS protection schemes with the data-plane simulator.

  python3 tests/test_graphs.py          (or: python3 -m pytest tests/)

For every host pair and every failure that leaves source and destination
connected, the simulator forwards a packet through primary rules, fast-failover
groups and tag rules.  Propositions 1 and 2 of the paper predict:
  * every single LINK failure is repaired in all three modes;
  * every single NODE failure (other than the source or egress switch) is
    repaired in 'node' mode.
"""
import itertools
import os
import sys

import networkx as nx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "experiments"))

from remas.core import graphs  # noqa: E402
from topos import kb_like  # noqa: E402


def _connected(g, s, d, edges=(), nodes=()):
    h = g.copy()
    h.remove_edges_from(edges)
    h.remove_nodes_from(nodes)
    return s in h and d in h and nx.has_path(h, s, d)


def coverage(name, mode, failure):
    kb, _ = kb_like(name)
    g = graphs.build_graph(kb)
    plan = graphs.protection_plan(kb, {"safety": 2}, mode=mode)
    dp = graphs.DataPlane(kb, plan, "safety")
    prim = graphs.primary_entries(kb)
    ok = tot = 0
    hosts = kb["hosts"]
    for hs, hd in itertools.permutations(hosts, 2):
        s, d = int(hs["dpid"]), int(hd["dpid"])
        path = graphs.path_from_entries(prim, kb, hs["ip"], hd["ip"])
        if len(path) < 2:
            continue
        if failure == "link":
            cases = [([(path[i], path[i + 1])], []) for i in range(len(path) - 1)]
        elif failure == "node":
            cases = [([], [x]) for x in path[1:-1]]
        else:  # double link: one on the path, one anywhere else
            cases = [([(path[i], path[i + 1]), e2], []) for i in range(len(path) - 1)
                     for e2 in g.edges if graphs.ekey(*e2) != graphs.ekey(path[i], path[i + 1])]
        for fe, fn in cases:
            if not _connected(g, s, d, fe, fn):
                continue
            r = dp.deliver(s, hd["ip"], failed_edges=fe, failed_nodes=fn)
            if r is None:
                continue
            tot += 1
            ok += bool(r)
    return ok, tot


def test_single_link_failures_all_modes():
    for name in ("ring8", "fattree4", "factory"):
        for mode in graphs.MODES:
            ok, tot = coverage(name, mode, "link")
            assert tot > 0 and ok == tot, (name, mode, ok, tot)


def test_single_node_failures_node_mode():
    for name in ("ring8", "fattree4", "factory"):
        ok, tot = coverage(name, "node", "node")
        assert tot > 0 and ok == tot, (name, ok, tot)


def test_tags_are_stable():
    kb, _ = kb_like("factory")
    for mode in graphs.MODES:
        alloc = graphs.TagAllocator()
        p1 = graphs.protection_plan(kb, {"safety": 2, "control": 1}, alloc, mode=mode)
        p2 = graphs.protection_plan(kb, {"safety": 2, "control": 1}, alloc, mode=mode)
        assert p1["alloc"] == p2["alloc"]


if __name__ == "__main__":
    for name in ("ring8", "fattree4", "factory"):
        for mode in graphs.MODES:
            print("%-9s %-5s link %s node %s" % (name, mode, coverage(name, mode, "link"), coverage(name, mode, "node")))
    test_single_link_failures_all_modes()
    test_single_node_failures_node_mode()
    test_tags_are_stable()
    print("ok")
