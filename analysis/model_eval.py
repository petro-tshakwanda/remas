#!/usr/bin/env python3
"""Analytical (deterministic) evaluation of the REMAS algorithms - no emulation.

  python3 analysis/model_eval.py --paper ../paper        (about 2-5 minutes)

Computes, for every topology and protection mode (dest | link | node):
  * data-plane coverage of single link, single switch and double link failures,
    by forwarding packets through the simulated rules (remas.core.graphs.DataPlane);
  * loop-free-alternate (LFA, RFC 5286) coverage for comparison;
  * OpenFlow state: flow entries, groups, tag rules, per-switch maximum;
  * path stretch under single link failures (delivered hops / shortest surviving path);
  * scaling of state and computation time on larger rings and fat trees;
  * network-calculus delay bounds of the engineered flows (factory, 100 Mb/s and 1 Gb/s);
  * green-mode idle links and best-effort stretch (factory).
Writes results/model.json and <paper>/model_macros.tex.
"""
import argparse
import itertools
import json
import os
import statistics as st
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "experiments"))

import networkx as nx  # noqa: E402
import yaml  # noqa: E402

from remas.core import graphs, nc  # noqa: E402
from topos import kb_like  # noqa: E402

TOPOS = ["tree3", "ring8", "ring16", "fattree4", "factory"]
SCALE = ["ring8", "ring16", "ring32", "ring64", "fattree4", "fattree6", "fattree8"]
N_CLASSES = 4          # safety, control, telemetry, best effort
PROTECTED = {"safety": 2, "control": 1}


def _connected(g, s, d, edges=(), nodes=()):
    h = g.copy()
    h.remove_edges_from(edges)
    h.remove_nodes_from(nodes)
    return s in h and d in h and nx.has_path(h, s, d)


def coverage(kb, plan, failure, max_pairs=None):
    g = graphs.build_graph(kb)
    dp = graphs.DataPlane(kb, plan, "safety")
    prim = graphs.primary_entries(kb)
    ok = tot = 0
    stretch = []
    hosts = kb["hosts"]
    pairs = list(itertools.permutations(hosts, 2))
    if max_pairs and len(pairs) > max_pairs:
        pairs = pairs[:: max(1, len(pairs) // max_pairs)]
    for hs, hd in pairs:
        s, d = int(hs["dpid"]), int(hd["dpid"])
        path = graphs.path_from_entries(prim, kb, hs["ip"], hd["ip"])
        if len(path) < 2:
            continue
        if failure == "link":
            cases = [([(path[i], path[i + 1])], []) for i in range(len(path) - 1)]
        elif failure == "node":
            cases = [([], [x]) for x in path[1:-1]]
        else:
            cases = [([(path[i], path[i + 1]), e2], []) for i in range(len(path) - 1)
                     for e2 in g.edges if graphs.ekey(*e2) != graphs.ekey(path[i], path[i + 1])]
        for fe, fn in cases:
            if not _connected(g, s, d, fe, fn):
                continue
            r = dp.deliver(s, hd["ip"], failed_edges=fe, failed_nodes=fn)
            if r is None:
                continue
            tot += 1
            if r:
                ok += 1
                if failure == "link":
                    h = g.copy()
                    h.remove_edges_from(fe)
                    best = nx.shortest_path_length(h, s, d)
                    if best > 0:
                        stretch.append(dp.hops / best)
    return {"ok": ok, "tot": tot, "pct": 100.0 * ok / tot if tot else float("nan"),
            "stretch_mean": st.mean(stretch) if stretch else float("nan"),
            "stretch_max": max(stretch) if stretch else float("nan")}


def state(kb, plan):
    prim = graphs.primary_entries(kb)
    per = {}
    for e in prim:
        per[e["dpid"]] = per.get(e["dpid"], 0) + N_CLASSES
    for r in plan["tagrules"]:
        per[r["dpid"]] = per.get(r["dpid"], 0) + 1
    for gr in plan["groups"]:
        per[gr["dpid"]] = per.get(gr["dpid"], 0) + 1
    base = N_CLASSES * len(prim)
    total = base + len(plan["tagrules"]) + len(plan["groups"])
    return {"flows_reactive": base, "groups": len(plan["groups"]), "tag_rules": len(plan["tagrules"]),
            "total": total, "overhead_pct": 100.0 * (total - base) / base if base else 0.0,
            "per_switch_max": max(per.values()) if per else 0}


def evaluate(name, intents, double=True):
    kb, meta = kb_like(name)
    g = graphs.build_graph(kb)
    res = {"switches": g.number_of_nodes(), "links": g.number_of_edges(), "hosts": len(kb["hosts"])}
    lc, lt = graphs.lfa_coverage(kb)
    res["lfa_pct"] = 100.0 * lc / lt if lt else float("nan")
    for mode in graphs.MODES:
        t0 = time.perf_counter()
        plan = graphs.protection_plan(kb, PROTECTED, mode=mode)
        ms = (time.perf_counter() - t0) * 1e3
        r = {"compute_ms": ms}
        r.update(state(kb, plan))
        for f in ("link", "node") + (("double",) if double else ()):
            r[f] = coverage(kb, plan, f, max_pairs=400 if f == "double" else None)
        res[mode] = r
    return res


def scaling(name):
    kb, _ = kb_like(name)
    g = graphs.build_graph(kb)
    out = {"switches": g.number_of_nodes(), "links": g.number_of_edges(), "hosts": len(kb["hosts"])}
    t0 = time.perf_counter()
    graphs.primary_entries(kb)
    out["routing_ms"] = (time.perf_counter() - t0) * 1e3
    for mode in ("dest", "node"):
        t0 = time.perf_counter()
        try:
            plan = graphs.protection_plan(kb, PROTECTED, mode=mode)
        except RuntimeError:  # more backup paths than the 12-bit VLAN tag space allows
            out[mode] = {"tags_exhausted": True}
            continue
        out[mode] = dict(state(kb, plan), compute_ms=(time.perf_counter() - t0) * 1e3, tags_exhausted=False,
                         tags=len(plan["groups"]))
    return out


def green(intents):
    kb, _ = kb_like("factory")
    g = graphs.build_graph(kb)
    prim = graphs.primary_entries(kb)
    crit = graphs.critical_edges(prim, kb, intents)
    grn = graphs.primary_entries(kb, graphs.green_weights(kb, crit))
    used_n = graphs.edges_used_by_entries(prim) | crit
    used_p = graphs.edges_used_by_entries(grn) | crit
    hosts = [h["ip"] for h in kb["hosts"]]
    hl = hg = 0
    for s_, d in itertools.permutations(hosts, 2):
        hl += max(len(graphs.path_from_entries(prim, kb, s_, d)) - 1, 0)
        hg += max(len(graphs.path_from_entries(grn, kb, s_, d)) - 1, 0)
    return {"links": g.number_of_edges(), "crit_links": len(crit), "idle_normal": g.number_of_edges() - len(used_n),
            "idle_peak": g.number_of_edges() - len(used_p), "be_hops_normal": hl, "be_hops_peak": hg,
            "be_stretch_pct": 100.0 * (hg - hl) / hl if hl else 0.0}


def bounds(intents):
    kb, _ = kb_like("factory")
    prim = graphs.primary_entries(kb)
    out = {}
    for mbps in (100, 1000):
        it = json.loads(json.dumps(intents))
        it.setdefault("network", {})["link_mbps"] = mbps
        r = nc.bounds(kb, prim, it)
        out["%dM" % mbps] = {"status": r["status"], "admitted": r["admitted"],
                             "worst": {k: v["bound_ms"] for k, v in r["worst"].items()},
                             "deadline": {k: v["deadline_ms"] for k, v in r["worst"].items()},
                             "flows": {k: v["flows"] for k, v in r["worst"].items()}}
    return out


def macros(res, path):
    lines = ["%% generated by analysis/model_eval.py"]

    def put(key, v):
        if isinstance(v, bool):
            v = "yes" if v else "no"
        elif isinstance(v, float):
            v = "n/a" if v != v else ("0" if v == 0 else ("%.0f" % v if abs(v) >= 100 else ("%.1f" % v if abs(v) >= 10 else "%.2f" % v)))
        lines.append("\\resdef{%s}{%s}" % (key, v))

    def walk(prefix, o):
        if isinstance(o, dict):
            for k, v in o.items():
                walk("%s/%s" % (prefix, k), v)
        elif isinstance(o, (int, float, bool, str)):
            put(prefix, o)
    walk("model", res)
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paper", default=None)
    ap.add_argument("--intents", default=os.path.join(ROOT, "config", "intents.yaml"))
    a = ap.parse_args()
    intents = yaml.safe_load(open(a.intents))
    res = {"topo": {t: evaluate(t, intents, double=(t != "tree3")) for t in TOPOS},
           "scale": {t: scaling(t) for t in SCALE},
           "green": green(intents), "nc": bounds(intents)}
    os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
    json.dump(res, open(os.path.join(ROOT, "results", "model.json"), "w"), indent=1)
    macros(res, os.path.join(a.paper or os.path.join(ROOT, "results"), "model_macros.tex"))
    for t, r in res["topo"].items():
        print("%-9s LFA %5.1f%%" % (t, r["lfa_pct"]) + "".join(
            "  %s: link %5.1f node %5.1f double %5.1f state %5d (+%3.0f%%)" % (
                m, r[m]["link"]["pct"], r[m]["node"]["pct"], r[m].get("double", {}).get("pct", float("nan")),
                r[m]["total"], r[m]["overhead_pct"]) for m in graphs.MODES))
    return res


if __name__ == "__main__":
    main()
