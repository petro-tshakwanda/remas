"""Deterministic network calculus for intent admission control.

Model (Le Boudec & Thiran; per-class strict priority, non-preemptive):
  * every engineered flow f of a class is constrained by a token bucket
    alpha_f(t) = b_f + r_f t at the network ingress;
  * every switch output port p serves queue levels in strict priority with
    line rate C; flows of the same queue level share one FIFO aggregate;
  * a level Q at port p therefore sees the rate-latency service curve
        beta(t) = (C - R_H(p)) * [t - (B_H(p) + L_low) / (C - R_H(p))]^+
    where B_H, R_H aggregate all higher levels and L_low is one maximum frame
    of a lower level (non-preemption), and the per-hop delay bound is
        D_Q(p) = (B_H(p) + B_Q(p) + L_low) / (C - R_H(p)) + tau
    valid when R_H(p) + R_Q(p) < C;
  * a flow's burst grows hop by hop: b_f(p_i) = b_f + r_f * sum_{j<i} D(p_j);
    the coupled bounds are computed by fixed-point iteration, starting from
    zero delays (monotone, so the iteration converges to the least fixed point
    when one exists, and diverges otherwise).
Units: bytes, bit/s, seconds.
"""
from __future__ import annotations

from typing import Dict, List

from . import graphs

DEFAULT_NET = {"link_mbps": 100.0, "per_hop_latency_us": 5.0, "max_frame_bytes": 1522}


def flows_from_intents(intents: dict) -> List[dict]:
    out = []
    for c in intents.get("classes", []):
        spec = c.get("flow")
        if not spec or not c.get("endpoints"):
            continue
        for src, dst in c["endpoints"]:
            out.append({"cls": c["name"], "level": int(c.get("queue", 0)), "src": src, "dst": dst,
                        "b": float(spec.get("burst_bytes", 1500)), "r": float(spec.get("rate_kbps", 100)) * 1e3 / 8,
                        "deadline": float(c.get("deadline_ms", 1e9)) / 1e3})
    return out


def _ports_on_path(g, kb, path: List[int], dst_ip: str):
    hosts = {h["ip"]: h for h in kb.get("hosts", [])}
    ports = [(path[i], graphs.port(g, path[i], path[i + 1])) for i in range(len(path) - 1)]
    ports.append((path[-1], int(hosts[dst_ip]["port"])))
    return ports


def bounds(kb: dict, entries: List[dict], intents: dict, iters: int = 200) -> dict:
    """End-to-end delay bound of every engineered flow (seconds), or inf."""
    net = dict(DEFAULT_NET, **(intents.get("network") or {}))
    C = net["link_mbps"] * 1e6 / 8          # bytes/s
    tau = net["per_hop_latency_us"] * 1e-6
    L = float(net["max_frame_bytes"])
    g = graphs.build_graph(kb)
    flows = flows_from_intents(intents)
    for f in flows:
        path = graphs.path_from_entries(entries, kb, f["src"], f["dst"])
        f["ports"] = _ports_on_path(g, kb, path, f["dst"]) if path else []
    flows = [f for f in flows if f["ports"]]
    levels = sorted({f["level"] for f in flows}, reverse=True)
    D = {}  # (port, level) -> per-hop bound
    status = "ok"
    for _ in range(iters):
        # bursts at each hop given current delays
        agg = {}  # (port, level) -> [B, R]
        for f in flows:
            acc = 0.0
            for p in f["ports"]:
                a = agg.setdefault((p, f["level"]), [0.0, 0.0])
                a[0] += f["b"] + f["r"] * acc
                a[1] += f["r"]
                acc += D.get((p, f["level"]), 0.0)
        newD = {}
        for (p, q), (B, R) in agg.items():
            BH = sum(v[0] for (pp, qq), v in agg.items() if pp == p and qq > q)
            RH = sum(v[1] for (pp, qq), v in agg.items() if pp == p and qq > q)
            if RH + R >= C:
                status = "unstable"
                newD[(p, q)] = float("inf")
                continue
            newD[(p, q)] = (BH + B + L) / (C - RH) + tau
        delta = max((abs(newD[k] - D.get(k, 0.0)) for k in newD), default=0.0)
        D = newD
        if status == "unstable" or any(v > 10.0 for v in D.values()):
            status = "diverged" if status == "ok" else status
            break
        if delta < 1e-12:
            break
    res = []
    for f in flows:
        e2e = sum(D.get((p, f["level"]), float("inf")) for p in f["ports"])
        res.append({"cls": f["cls"], "src": f["src"], "dst": f["dst"], "hops": len(f["ports"]),
                    "bound_ms": e2e * 1e3, "deadline_ms": f["deadline"] * 1e3, "ok": e2e <= f["deadline"]})
    worst = {}
    for r in res:
        w = worst.setdefault(r["cls"], {"bound_ms": 0.0, "deadline_ms": r["deadline_ms"], "flows": 0, "ok": True})
        w["bound_ms"] = max(w["bound_ms"], r["bound_ms"])
        w["flows"] += 1
        w["ok"] = w["ok"] and r["ok"]
    return {"status": status, "flows": res, "worst": worst, "levels": levels, "net": net,
            "admitted": status == "ok" and all(r["ok"] for r in res)}
