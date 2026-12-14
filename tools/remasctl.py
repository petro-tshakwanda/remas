#!/usr/bin/env python3
"""Operator CLI for a running REMAS stack.

  python3 tools/remasctl.py health                 # replicas, leaders, heartbeat age
  python3 tools/remasctl.py explain [-n 20]        # what the agents decided and why
  python3 tools/remasctl.py grid peak|normal       # send a demand-response signal (IoE)
  python3 tools/remasctl.py proposals              # wait for green-mode proposals (REMAS_GREEN_AUTO=0)
  python3 tools/remasctl.py approve <id> | reject <id>
  python3 tools/remasctl.py crash <role|agent-id>  # fault injection (leader of a role, or one replica)
  python3 tools/remasctl.py intents config/intents.yaml   # replace intents at run time (admission-checked)
  python3 tools/remasctl.py bounds                 # network-calculus delay bounds of engineered flows
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from remas.hostclient import HostClient  # noqa: E402

API = "http://127.0.0.1:8090"
ROLES = {"topology", "routing", "resilience", "intent", "green", "flowbuilder"}


def pub(topic, content, retain=False):
    c = HostClient("operator")
    c.publish(topic, content, retain=retain)
    c.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd")
    ap.add_argument("arg", nargs="?")
    ap.add_argument("-n", type=int, default=20)
    ap.add_argument("--force", action="store_true", help="intents: install even if a deadline is violated")
    a = ap.parse_args()
    if a.cmd == "health":
        d = json.load(urllib.request.urlopen(API + "/health", timeout=3))
        for k in sorted(d):
            v = d[k]
            print("%-15s %-11s %-8s %6.0f ms ago %s" % (k, v["role"], "LEADER" if v["leader"] else "standby",
                                                        v["last_ms_ago"], "DEAD" if v["dead"] else ""))
    elif a.cmd == "explain":
        for e in json.load(urllib.request.urlopen(API + "/explain?n=%d" % a.n, timeout=3)):
            print("[%s] %s" % (e["agent"], e["text"]))
    elif a.cmd == "grid":
        pub("grid/signal", {"mode": a.arg or "normal", "source": "operator"}, retain=True)
    elif a.cmd == "proposals":
        HostClient("operator", ["remas/proposal"],
                   on_message=lambda c, u, m: print(json.dumps(json.loads(m.payload)["content"], indent=1)))
        print("waiting for proposals (Ctrl-C to stop)...")
        while True:
            time.sleep(1)
    elif a.cmd in ("approve", "reject"):
        pub("remas/approval/%s" % a.arg, {"approve": a.cmd == "approve"})
    elif a.cmd == "crash":
        topic = "remas/fault/role/%s" % a.arg if a.arg in ROLES else "remas/fault/%s" % a.arg
        pub(topic, {"kind": "crash"})
    elif a.cmd == "intents":
        d = yaml.safe_load(open(a.arg))
        if a.force:
            d["force"] = True
        req = urllib.request.Request(API + "/intents", data=json.dumps(d).encode(), method="PUT",
                                     headers={"Content-Type": "application/json"})
        try:
            print(urllib.request.urlopen(req, timeout=5).read().decode())
        except urllib.error.HTTPError as e:
            print("REFUSED (%d): %s" % (e.code, e.read().decode()))
    elif a.cmd == "bounds":
        d = json.load(urllib.request.urlopen(API + "/bounds", timeout=5))
        for k, v in (d.get("worst") or {}).items():
            print("%-10s worst bound %8.3f ms   deadline %6.1f ms   %s" % (k, v["bound_ms"], v["deadline_ms"],
                                                                       "OK" if v["ok"] else "VIOLATED"))
        print("status:", d.get("status"))
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
