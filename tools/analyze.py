#!/usr/bin/env python3
"""Turn raw experiment output (results/e1..e5) into the numbers, LaTeX macros and
figures used by the paper.

  python3 tools/analyze.py --results results --paper ../paper

Writes:
  results/summary.json          every statistic
  <paper>/results_macros.tex    \\resdef{key}{value} lines read by the manuscript
  <paper>/figures/*.pdf         figures included by the manuscript (if present)
"""
import argparse
import csv
import glob
import json
import math
import os
import statistics as st

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

# one journal column, three font sizes, open frame (publication style)
plt.rcParams.update({
    "font.size": 9, "axes.labelsize": 9, "axes.titlesize": 9, "legend.fontsize": 8,
    "xtick.labelsize": 7, "ytick.labelsize": 7, "axes.spines.top": False, "axes.spines.right": False,
    "legend.frameon": False, "savefig.bbox": "tight", "pdf.fonttype": 42, "axes.titlelocation": "left",
})
COL = (3.5, 2.6)
C = {"proactive": "#1f5fa8", "reactive": "#c0392b", "warm": "#1f5fa8", "cold": "#8c8c8c",
     "idle": "#8c8c8c", "noqos": "#c0392b", "qos": "#1f5fa8", "normal": "#8c8c8c", "peak": "#2e8b57"}


def read_probe(path):
    rows = []
    with open(path) as f:
        for r in csv.DictReader(f):
            rows.append((int(r["seq"]), int(r["tx_ns"]), int(r["rx_ns"])))
    return rows


def outage(rows, t_fail, rate, n_sent):
    """Outage = longest run of consecutively lost probes x probe interval
    (0 when nothing is lost; tail losses until the end of sending count)."""
    iv = 1e3 / rate
    seqs = {r[0] for r in rows}
    run = best = 0
    for s in range(n_sent):
        if s in seqs:
            run = 0
        else:
            run += 1
            best = max(best, run)
    lost = n_sent - len([s for s in seqs if s < n_sent])
    return {"outage_ms": best * iv, "lost": lost, "lost_ms": lost * iv}


def latency(rows):
    return sorted((r[2] - r[1]) / 1e6 for r in rows)


def pct(xs, p):
    if not xs:
        return float("nan")
    k = (len(xs) - 1) * p / 100.0
    f, c = math.floor(k), math.ceil(k)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def ci95(xs):
    """Half-width of the two-sided 95% confidence interval of the mean (Student t)."""
    xs = [x for x in xs if not math.isnan(x)]
    if len(xs) < 2:
        return float("nan")
    try:
        from scipy.stats import t as _t
        q = float(_t.ppf(0.975, len(xs) - 1))
    except ImportError:  # normal approximation
        q = 1.96
    return q * st.stdev(xs) / math.sqrt(len(xs))


def summ(xs):
    xs = [x for x in xs if x is not None and not math.isnan(x)]
    if not xs:
        return {"n": 0}
    s = sorted(xs)
    return {"n": len(xs), "mean": st.mean(xs), "sd": st.stdev(xs) if len(xs) > 1 else 0.0, "ci95": ci95(xs),
            "median": pct(s, 50), "p95": pct(s, 95), "max": s[-1], "min": s[0]}


def first_after(evs, t, typ, cond=lambda e: True):
    c = [e for e in evs if e.get("type") == typ and e.get("ts", 0) >= t and cond(e)]
    return min((e["ts"] for e in c), default=None)


# --------------------------------------------------------------------------- #
def e1(root):
    out = {}
    for d in sorted(glob.glob(os.path.join(root, "e1", "*"))):
        if not os.path.isdir(d):
            continue
        lab = os.path.basename(d)
        res = {"safety": [], "be": [], "detect": [], "kb": [], "plan": [], "install": []}
        for mf in sorted(glob.glob(os.path.join(d, "run*_meta.json"))):
            m = json.load(open(mf))
            dur = json.load(open(os.path.join(d, "setup.json")))["args"]["duration"] if os.path.exists(
                os.path.join(d, "setup.json")) else 4.0
            n = int(m["rate"] * dur)
            for cls in ("safety", "be"):
                rows = read_probe(mf.replace("_meta.json", "_%s.csv" % cls))
                res[cls].append(outage(rows, m["t_fail_ns"], m["rate"], n))
            t = m["t_fail_ns"]
            ps = [e for e in m.get("sdn_events", []) if e["type"] in ("port_status", "link_delete") and e["ts"] >= t]
            det = min((e["ts"] for e in ps), default=None)
            kb = first_after(m["events"], t, "kb_published")
            pl = first_after(m["events"], t, "primary_computed")
            ps = ps or [e for e in m.get("sdn_events", []) if e["type"] == "port_status" and e["ts"] >= t]
            ins = first_after(m["events"], t, "fb_repaired") or \
                first_after(m["events"], t, "fb_applied", lambda e: e.get("calls", 0) > 0)
            ins_end = ins + 0 if ins else None
            for k, v in (("detect", det), ("kb", kb), ("plan", pl), ("install", ins_end)):
                res[k].append((v - t) / 1e6 if v else float("nan"))
        so = [r["outage_ms"] for r in res["safety"]]
        out[lab] = {
            "runs": len(res["safety"]),
            "safety_within50_pct": 100.0 * sum(1 for x in so if x <= 50.0) / len(so) if so else float("nan"),
            "be_within50_pct": 100.0 * sum(1 for r in res["be"] if r["outage_ms"] <= 50.0) / len(res["be"]) if res["be"] else float("nan"),
            "safety_outage": summ([r["outage_ms"] for r in res["safety"]]),
            "safety_lost": summ([r["lost"] for r in res["safety"]]),
            "be_outage": summ([r["outage_ms"] for r in res["be"]]),
            "be_lost": summ([r["lost"] for r in res["be"]]),
            "t_detect": summ(res["detect"]), "t_kb": summ(res["kb"]), "t_plan": summ(res["plan"]),
            "t_install": summ(res["install"]),
            "_raw": {"safety": [r["outage_ms"] for r in res["safety"]], "be": [r["outage_ms"] for r in res["be"]]},
        }
    return out


def e2(root):
    out = {}
    for d in sorted(glob.glob(os.path.join(root, "e2", "*"))):
        lab = os.path.basename(d)
        r = {k: [] for k in ("detect", "takeover", "ready", "reconv", "safety", "be")}
        for mf in sorted(glob.glob(os.path.join(d, "run*_meta.json"))):
            m = json.load(open(mf))
            ev, role = m["events"], m.get("role", "flowbuilder")
            crash = first_after(ev, 0, "fault_injected", lambda e: e.get("role") == role and e.get("was_leader")) \
                or m.get("t_crash_cmd_ns")
            det = first_after(ev, crash, "peer_dead", lambda e: e.get("role") == role)
            tk = first_after(ev, crash, "became_leader", lambda e: e.get("role") == role)
            rd = first_after(ev, crash, "fb_takeover_ready")
            r["detect"].append((det - crash) / 1e6 if det else float("nan"))
            r["takeover"].append((tk - crash) / 1e6 if tk else float("nan"))
            r["ready"].append((rd - crash) / 1e6 if rd else float("nan"))
            if m.get("t_fail_ns"):
                rc = first_after(ev, m["t_fail_ns"], "fb_applied", lambda e: e.get("calls", 0) > 0)
                r["reconv"].append((rc - m["t_fail_ns"]) / 1e6 if rc else float("nan"))
            n = int(m["rate"] * 5.0)
            t_ref = m.get("t_fail_ns") or crash
            for cls in ("safety", "be"):
                rows = read_probe(mf.replace("_meta.json", "_%s.csv" % cls))
                r[cls].append(outage(rows, t_ref, m["rate"], n)["outage_ms"])
        out[lab] = {k: summ(v) for k, v in r.items()}
    return out


def e3(root):
    out = {}
    for cond in ("idle", "noqos", "qos"):
        files = sorted(glob.glob(os.path.join(root, "e3", "%s_run*_safety.csv" % cond)))
        if not files:
            continue
        lat, loss = [], []
        setup = json.load(open(os.path.join(root, "e3", "setup.json")))["args"]
        n = int(setup["rate"] * (setup["duration"] - 1.0))
        for f in files:
            rows = read_probe(f)
            lat += latency(rows)
            loss.append(100.0 * (n - len({r[0] for r in rows})) / n)
        lat.sort()
        out[cond] = {"p50": pct(lat, 50), "p99": pct(lat, 99), "max": lat[-1] if lat else float("nan"),
                     "loss_pct": summ(loss), "_lat": lat[:: max(1, len(lat) // 2000)]}
    return out


def e4(root):
    f = os.path.join(root, "e4", "e4_rows.json")
    if not os.path.exists(f):
        return {}
    rows = json.load(open(f))
    out = {}
    for r in rows:
        out.setdefault(r["topo"], []).append(r)
    keys = ("discovery_ms", "host_learning_ms", "convergence_ms", "kb_updates", "kb_bytes_final", "primary_ms_max",
            "protection_ms_max", "fb_apply_ms_max", "flows", "groups", "coverage")
    return {t: {"switches": v[0]["switches"], "links": v[0]["links"], "hosts": v[0]["hosts"],
                **{k: summ([x[k] for x in v]) for k in keys}} for t, v in out.items()}


def e5(root):
    f = os.path.join(root, "e5", "e5_rows.json")
    if not os.path.exists(f):
        return {}
    rows = json.load(open(f))
    out = {}
    for mode in ("normal", "peak"):
        rs = [r for r in rows if r["mode"] == mode]
        lat = []
        for r in rs:
            p = r["safety_csv"]
            if not os.path.exists(p):
                p = os.path.join(root, "e5", os.path.basename(p))
            if os.path.exists(p):
                lat += latency(read_probe(p))
        lat.sort()
        out[mode] = {"idle_links": summ([r["idle_links"] for r in rs if r["idle_links"] is not None]),
                     "links": rs[0]["links"] if rs else None,
                     "be_hops_latency": rs[0]["be_hops_latency"] if rs else None,
                     "be_hops_green": summ([r["be_hops_green"] for r in rs]),
                     "safety_p50": pct(lat, 50), "safety_p99": pct(lat, 99)}
    return out


def e6(root):
    out = {}
    for d in sorted(glob.glob(os.path.join(root, "e6", "*"))):
        if not os.path.isdir(d):
            continue
        lab = os.path.basename(d)
        r = {k: [] for k in ("reconnect_last", "reconnected", "republish", "repair", "safety", "be")}
        for mf in sorted(glob.glob(os.path.join(d, "run*_meta.json"))):
            m = json.load(open(mf))
            tk, ev = m["t_kill_ns"], m["events"]
            rec = [e["ts"] for e in ev if e.get("type") == "bus_reconnected" and e["ts"] >= tk]
            r["reconnected"].append(len(rec))
            r["reconnect_last"].append((max(rec) - tk) / 1e6 if rec else float("nan"))
            rp = [e["ts"] for e in ev if e.get("type") == "republish" and e["ts"] >= tk]
            r["republish"].append((max(rp) - tk) / 1e6 if rp else float("nan"))
            if m.get("t_fail_ns"):
                rc = first_after(ev, m["t_fail_ns"], "fb_repaired")
                r["repair"].append((rc - m["t_fail_ns"]) / 1e6 if rc else float("nan"))
            n = int(m["rate"] * m.get("duration", 6.0))
            for cls in ("safety", "be"):
                rows = read_probe(mf.replace("_meta.json", "_%s.csv" % cls))
                r[cls].append(outage(rows, tk, m["rate"], n)["outage_ms"])
        out[lab] = {k: summ(v) for k, v in r.items()}
    return out


def cliffs_delta(a, b):
    """P(A > B) - P(A < B); |d| < 0.147 negligible, < 0.33 small, < 0.474 medium, else large."""
    if not a or not b:
        return float("nan")
    gt = sum(1 for x in a for y in b if x > y)
    lt = sum(1 for x in a for y in b if x < y)
    return (gt - lt) / float(len(a) * len(b))


COMPARE = [  # (name, experiment, label A, label B, metric key in _raw)
    ("e1_protection_safety", "e1", "reactive", "proactive", "safety"),
    ("e1_node_safety", "e1", "node_reactive", "node_proactive", "safety"),
    ("e1_gray_safety", "e1", "gray_nobfd", "gray_bfd", "safety"),
    ("e1_southbound_be", "e1", "reactive_rest", "reactive", "be"),
]


def statistics(S):
    """Two-sided Mann-Whitney U test and Cliff's delta between configurations."""
    try:
        from scipy.stats import mannwhitneyu
    except ImportError:
        mannwhitneyu = None
    out = {}
    for name, exp, la, lb, key in COMPARE:
        A = [x for x in S.get(exp, {}).get(la, {}).get("_raw", {}).get(key, []) if not math.isnan(x)]
        B = [x for x in S.get(exp, {}).get(lb, {}).get("_raw", {}).get(key, []) if not math.isnan(x)]
        if len(A) < 3 or len(B) < 3:
            continue
        res = {"n_a": len(A), "n_b": len(B), "median_a": pct(sorted(A), 50), "median_b": pct(sorted(B), 50),
               "cliffs_delta": cliffs_delta(A, B)}
        if mannwhitneyu is not None:
            u = mannwhitneyu(A, B, alternative="two-sided")
            res.update({"U": float(u.statistic), "p": float(u.pvalue)})
        out[name] = res
    # Holm-Bonferroni adjustment over the family of comparisons that have a p-value
    named = sorted([k for k in out if "p" in out[k]], key=lambda k: out[k]["p"])
    m, run = len(named), 0.0
    for i, k in enumerate(named):
        run = max(run, min(1.0, (m - i) * out[k]["p"]))
        out[k]["p_holm"] = run
    return out


# --------------------------------------------------------------------------- #
def flatten(prefix, obj, out):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not k.startswith("_"):
                flatten("%s/%s" % (prefix, k) if prefix else k, v, out)
    elif isinstance(obj, (int, float)) and obj is not None:
        out[prefix] = obj


def fmt(v, key=""):
    if isinstance(v, float) and (key.endswith("/p") or key.endswith("/p_holm")) and not math.isnan(v):
        return "%.1e" % v if v < 0.001 else "%.3f" % v
    if isinstance(v, float):
        if math.isnan(v):
            return "n/a"
        return "%.0f" % v if abs(v) >= 100 else ("%.1f" % v if abs(v) >= 10 else "%.2f" % v)
    return str(v)


def figures(S, figdir):
    os.makedirs(figdir, exist_ok=True)
    made = []
    if S.get("e1"):
        order = ["proactive", "reactive", "node_proactive", "node_reactive", "gray_bfd", "gray_nobfd", "reactive_rest"]
        labs = [l for l in order if l in S["e1"]] + [l for l in sorted(S["e1"]) if l not in order]
        nice = {"proactive": "link\nREMAS", "reactive": "link\nreactive", "node_proactive": "switch\nREMAS",
                "node_reactive": "switch\nreactive", "gray_bfd": "silent\nBFD", "gray_nobfd": "silent\nno BFD",
                "reactive_rest": "link\nreactive,\nper-rule REST"}
        fig, ax = plt.subplots(figsize=(7.2, 2.8))
        for k, lab in enumerate(labs):
            for cls, mk, dx in (("safety", "o", -0.18), ("be", "s", 0.18)):
                ys = [x for x in S["e1"][lab]["_raw"][cls] if not math.isnan(x)]
                xs = [k + dx + 0.06 * ((i % 5) - 2) / 2 for i in range(len(ys))]
                col = "#1f5fa8" if "reactive" not in lab and "nobfd" not in lab else "#c0392b"
                ax.scatter(xs, ys, s=10, marker=mk, facecolor=col if cls == "safety" else "white",
                           edgecolor=col, linewidth=0.8, zorder=3)
                if ys:
                    m = st.median(ys)
                    ax.plot([k + dx - 0.12, k + dx + 0.12], [m, m], color="black", lw=1.4, zorder=4)
        ax.axhline(50, color="#8c8c8c", lw=0.8, ls=":")
        ax.text(len(labs) - 0.5, 50, "50 ms", va="bottom", ha="right", fontsize=7, color="#555555")
        ax.set_xticks(range(len(labs)))
        ax.set_xticklabels([nice.get(l, l) for l in labs])
        ax.set_yscale("symlog", linthresh=1)
        ax.set_ylim(-0.3, None)
        ax.set_ylabel("Outage per run (ms)")
        ax.set_title("Failure type and recovery mechanism", pad=22)
        from matplotlib.lines import Line2D
        hd = [Line2D([], [], ls="", marker="o", color="#333333", ms=4, label="safety (filled)"),
              Line2D([], [], ls="", marker="s", mfc="white", color="#333333", ms=4, label="best effort (open)"),
              Line2D([], [], ls="", marker="o", color="#1f5fa8", ms=4, label="REMAS protection / BFD"),
              Line2D([], [], ls="", marker="o", color="#c0392b", ms=4, label="no data-plane repair"),
              Line2D([], [], color="black", lw=1.4, label="median")]
        ax.legend(handles=hd, loc="lower left", bbox_to_anchor=(0, 1.0), ncol=5, fontsize=7, frameon=False,
                  handletextpad=0.3, columnspacing=1.0)
        fig.savefig(os.path.join(figdir, "e1_outage.pdf"))
        plt.close(fig)
        made.append("e1_outage.pdf")
    if S.get("e2"):
        labs = [l for l in ("warm", "warm_lf", "cold", "cold_lf") if l in S["e2"]]
        fig, ax = plt.subplots(figsize=COL)
        keys = [("detect", "detection"), ("takeover", "take-over"), ("ready", "state ready")]
        marks = {"warm": "o", "warm_lf": "^", "cold": "s", "cold_lf": "D"}
        names = {"warm": "warm", "warm_lf": "warm + link failure", "cold": "cold", "cold_lf": "cold + link failure"}
        for i, lab in enumerate(labs):
            xs = [x + (i - (len(labs) - 1) / 2) * 0.15 for x in range(len(keys))]
            vals = [S["e2"][lab][k].get("mean", float("nan")) for k, _ in keys]
            errs = [S["e2"][lab][k].get("ci95", 0) or 0 for k, _ in keys]
            base = lab.split("_")[0]
            ax.errorbar(xs, vals, yerr=errs, fmt=marks[lab], color=C.get(base, "#555555"),
                        mfc="white" if "lf" in lab else C.get(base, "#555555"), capsize=2, label=names[lab])
        ax.set_xticks(range(len(keys)))
        ax.set_xticklabels([k[1] for k in keys])
        ax.set_yscale("log")
        ax.set_ylabel("Time after crash (ms)")
        ax.set_title("Flow-builder crash: warm vs cold standby")
        ax.legend(loc="upper left")
        fig.savefig(os.path.join(figdir, "e2_takeover.pdf"))
        plt.close(fig)
        made.append("e2_takeover.pdf")
    if S.get("e3"):
        fig, ax = plt.subplots(figsize=COL)
        ls = {"idle": ":", "noqos": "--", "qos": "-"}
        names = {"idle": "no congestion", "noqos": "congestion, shared queue", "qos": "congestion, intent queues"}
        for cond, v in S["e3"].items():
            xs = v["_lat"]
            if xs:
                ax.plot(xs, [i / len(xs) for i in range(len(xs))], ls[cond], color=C[cond], label=names[cond])
        ax.set_xscale("log")
        ax.set_xlabel("Safety one-way latency (ms)")
        ax.set_ylabel("CDF")
        ax.set_title("Intent-driven isolation of safety traffic")
        ax.legend(loc="center")
        fig.savefig(os.path.join(figdir, "e3_latency_cdf.pdf"))
        plt.close(fig)
        made.append("e3_latency_cdf.pdf")
    if S.get("e4"):
        order = [t for t in ("tree1", "tree2", "tree3", "ring8", "ring16", "fattree4", "factory") if t in S["e4"]]
        fig, ax = plt.subplots(figsize=COL)
        for key, mk, lab in (("discovery_ms", "o", "topology discovery"), ("convergence_ms", "s", "plan to flows installed")):
            ys = [S["e4"][t][key].get("mean", float("nan")) for t in order]
            es = [S["e4"][t][key].get("ci95", 0) for t in order]
            ax.errorbar(range(len(order)), ys, yerr=es, marker=mk, capsize=2, label=lab, color="#1f5fa8" if mk == "o" else "#8c8c8c")
        ax.set_xticks(range(len(order)))
        ax.set_xticklabels(order, rotation=30)
        ax.set_ylabel("Time (ms)")
        ax.set_yscale("log")
        ax.set_title("Knowledge building and convergence per topology")
        from matplotlib.ticker import FuncFormatter, NullFormatter, LogLocator
        ax.yaxis.set_major_locator(LogLocator(base=10, subs=(1.0, 2.0, 5.0)))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: "%g" % v))
        ax.yaxis.set_minor_formatter(NullFormatter())
        ax.legend()
        fig.savefig(os.path.join(figdir, "e4_scale.pdf"))
        plt.close(fig)
        made.append("e4_scale.pdf")
    return made


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results")
    ap.add_argument("--paper", default=None, help="paper folder: writes results_macros.tex and figures/")
    a = ap.parse_args()
    S = {"e1": e1(a.results), "e2": e2(a.results), "e3": e3(a.results), "e4": e4(a.results), "e5": e5(a.results),
         "e6": e6(a.results)}
    S["stats"] = statistics(S)
    sec = os.path.join(a.results, "security.json")
    if os.path.exists(sec):
        d = json.load(open(sec))
        S["sec"] = {"passed": d["passed"], "total": d["total"]}
    with open(os.path.join(a.results, "summary.json"), "w") as f:
        json.dump({k: v for k, v in S.items()}, f, indent=1, default=lambda o: None)
    flat = {}
    flatten("", S, flat)
    target = a.paper or a.results
    os.makedirs(target, exist_ok=True)
    with open(os.path.join(target, "results_macros.tex"), "w") as f:
        f.write("%% generated by tools/analyze.py - do not edit\n")
        for k in sorted(flat):
            f.write("\\resdef{%s}{%s}\n" % (k, fmt(flat[k], k)))
    made = figures(S, os.path.join(target, "figures"))
    print("wrote %d values; figures: %s" % (len(flat), ", ".join(made) or "none"))
    for k in sorted(flat):
        if k.endswith("/mean") or k.endswith("/p99") or k.endswith("/p50"):
            print("  %-45s %s" % (k, fmt(flat[k])))


if __name__ == "__main__":
    main()
