"""Intent agent: the human-facing entry point (Industry 5.0 human-centricity).

* Loads operator intents (traffic classes, protection, queues) from YAML.
* Validates them and publishes kb/intents (retained).
* Admission control: computes network-calculus delay bounds for every
  engineered flow (remas/core/nc.py) on the current topology and routing,
  publishes them on kb/bounds, explains violations, and refuses an operator
  change through the API that would break a deadline (HTTP 409).
* Exposes a small HTTP API for operators:
    GET  /intents        current intents
    PUT  /intents        replace intents (JSON body, same schema as YAML)
    GET  /explain?n=50   last explanations published by all agents
    GET  /bounds         network-calculus delay bounds of engineered flows
    GET  /health         liveness of every agent replica (from heartbeats)
"""
from __future__ import annotations

import collections
import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import yaml

from ..agentbase import Agent
from ..bus import now_ns
from ..core import nc

log = logging.getLogger("remas.intent")

DEFAULT_BE = {"name": "best_effort", "match": {}, "queue": 0, "priority": 10, "profile": "green", "protect": False}


def validate(intents: dict) -> list:
    errs = []
    seen = set()
    for c in intents.get("classes", []):
        n = c.get("name")
        if not n or n in seen:
            errs.append("class name missing or duplicated: %r" % n)
        seen.add(n)
        if c.get("protect") and c.get("profile", "latency") != "latency":
            errs.append("class %s: protected classes must use the 'latency' profile" % n)
        if n != "best_effort" and not (11 <= int(c.get("priority", 20)) <= 39):
            errs.append("class %s: priority must be within 11..39" % n)
        f = c.get("flow")
        if f is not None and (float(f.get("burst_bytes", 0)) <= 0 or float(f.get("rate_kbps", 0)) <= 0):
            errs.append("class %s: flow needs positive burst_bytes and rate_kbps" % n)
        m = c.get("match", {})
        if ("udp_dst" in m or "udp_src" in m) and m.get("ip_proto") != 17:
            errs.append("class %s: udp ports need ip_proto 17" % n)
    return errs


class IntentAgent(Agent):
    role = "intent"

    def __init__(self, agent_id):
        super().__init__(agent_id)
        self.path = os.environ.get("REMAS_INTENTS", "config/intents.yaml")
        self.intents = None
        self.explanations = collections.deque(maxlen=500)
        self.health = {}
        self.kb = self.primary = None
        self._last_bounds = None

    def setup(self):
        with open(self.path) as f:
            self.intents = yaml.safe_load(f)
        # revision: file mtime; an operator change through the API gets "now".
        # Replicas adopt a retained intent set only if it is newer than theirs.
        self.intents["revision"] = int(os.path.getmtime(self.path) * 1e9)
        self.intents.setdefault("classes", [])
        if not any(c["name"] == "best_effort" for c in self.intents["classes"]):
            self.intents["classes"].append(dict(DEFAULT_BE))
        errs = validate(self.intents)
        if errs:
            raise SystemExit("invalid intents: " + "; ".join(errs))
        self.bus.subscribe("remas/explain", lambda t, d: self.explanations.append(d))
        # standby replicas follow operator changes made through the leader
        self.bus.subscribe("kb/intents", self.on_retained_intents)
        self.bus.subscribe("remas/hb/#", self.on_hb)
        self.bus.subscribe("kb/topology", self.on_kb)
        self.bus.subscribe("plan/primary", self.on_primary)

    def on_kb(self, t, d):
        self.kb = d.get("content")

    def on_primary(self, t, d):
        self.primary = d.get("content")
        self.check_bounds()

    def compute_bounds(self, intents):
        if not self.kb or not self.primary:
            return None
        return nc.bounds(self.kb, self.primary.get("profiles", {}).get("latency", []), intents)

    def check_bounds(self):
        if not self.is_leader:
            return
        r = self.compute_bounds(self.intents)
        if r is None:
            return
        sig = (r["status"], tuple(sorted((k, round(v["bound_ms"], 4)) for k, v in r["worst"].items())))
        if sig == self._last_bounds:
            return
        self._last_bounds = sig
        self.bus.publish("kb/bounds", r, retain=True)
        self.bus.event("nc_bounds", status=r["status"], admitted=r["admitted"],
                       worst={k: v["bound_ms"] for k, v in r["worst"].items()})
        parts = ["%s %.3f ms (deadline %.1f ms)" % (k, v["bound_ms"], v["deadline_ms"]) for k, v in r["worst"].items()]
        if r["admitted"]:
            self.bus.explain("Worst-case delay bounds on the current routes: " + "; ".join(parts) + ".")
        else:
            bad = [f for f in r["flows"] if not f["ok"]]
            self.bus.explain("WARNING: deadline not guaranteed (%s) for %d engineered flow(s), e.g. %s -> %s; bounds: %s." % (
                r["status"], len(bad), bad[0]["src"] if bad else "?", bad[0]["dst"] if bad else "?", "; ".join(parts)))

    def on_retained_intents(self, topic, data):
        c = data.get("content")
        if c and int(c.get("revision", 0)) > int((self.intents or {}).get("revision", 0)):
            self.intents = c

    def on_hb(self, topic, data):
        _, _, role, aid = topic.split("/", 3)
        self.health[aid] = {"role": role, "leader": data.get("leader"), "dead": bool(data.get("dead")),
                            "last_ms_ago": 0, "_ns": now_ns()}

    def republish(self):
        self.publish()

    def on_lead(self):
        self.publish()
        port = int(os.environ.get("REMAS_INTENT_HTTP", "8090"))
        if not getattr(self, "_http", None):
            self._http = ThreadingHTTPServer(("0.0.0.0", port), self.handler())
            threading.Thread(target=self._http.serve_forever, daemon=True).start()
            log.info("intent API on :%d", port)

    def publish(self):
        self.bus.publish("kb/intents", self.intents, retain=True)
        names = ", ".join("%s(q%s%s)" % (c["name"], c.get("queue", 0), ",protected" if c.get("protect") else "")
                          for c in self.intents["classes"])
        self.bus.explain("Operator intents active: " + names)

    def handler(self):
        agent = self

        class H(BaseHTTPRequestHandler):
            def _send(self, code, obj):
                body = json.dumps(obj, indent=2).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                if u.path == "/intents":
                    return self._send(200, agent.intents)
                if u.path == "/explain":
                    n = int(parse_qs(u.query).get("n", ["50"])[0])
                    return self._send(200, list(agent.explanations)[-n:])
                if u.path == "/bounds":
                    return self._send(200, agent.compute_bounds(agent.intents) or {"status": "no topology yet"})
                if u.path == "/health":
                    now = now_ns()
                    out = {k: dict(v, last_ms_ago=round((now - v["_ns"]) / 1e6, 1)) for k, v in agent.health.items()}
                    for v in out.values():
                        v.pop("_ns", None)
                    return self._send(200, out)
                self._send(404, {"error": "unknown path"})

            def do_PUT(self):
                if urlparse(self.path).path != "/intents":
                    return self._send(404, {"error": "unknown path"})
                try:
                    new = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                except ValueError:
                    return self._send(400, {"error": "invalid JSON"})
                new.setdefault("classes", [])
                if not any(c.get("name") == "best_effort" for c in new["classes"]):
                    new["classes"].append(dict(DEFAULT_BE))
                force = bool(new.pop("force", False))
                errs = validate(new)
                if errs:
                    return self._send(400, {"errors": errs})
                b = agent.compute_bounds(new)
                if b is not None and not b["admitted"] and not force:
                    return self._send(409, {"error": "intent would break a latency deadline", "status": b["status"],
                                            "violations": [f for f in b["flows"] if not f["ok"]],
                                            "hint": "relax the deadline or the flow envelope, or resend with force"})
                new["revision"] = now_ns()
                agent.intents = new
                agent.publish()
                agent._last_bounds = None
                agent.check_bounds()
                self._send(200, {"ok": True, "bounds": (b or {}).get("worst")})

        return H
