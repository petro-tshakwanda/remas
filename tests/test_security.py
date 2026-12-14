#!/usr/bin/env python3
"""Functional test of the secure bus profile (run with the stack up and
REMAS_SECURE=1 in .env, after scripts/make_mqtt_security.sh):

  python3 tests/test_security.py

Checks
  1. a client without credentials is refused
  2. a client that does not trust the REMAS CA cannot connect (TLS verification)
  3. a role cannot publish another role's knowledge: 'green' forging kb/topology
     is dropped by the broker, while the same user's own topic is delivered
"""
import json
import os
import ssl
import sys
import time

import paho.mqtt.client as mqtt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from remas.hostclient import HostClient  # noqa: E402  (loads .env)
from remas.bus import broker_list, credentials  # noqa: E402

host, port = broker_list()[0]
ca = os.environ.get("REMAS_MQTT_CA")
results = []


def try_connect(user=None, pw=None, cafile=None):
    rc = {"v": None}
    c = mqtt.Client(client_id="sec-test-%d" % time.time_ns())
    c.on_connect = lambda cl, u, f, r: rc.__setitem__("v", r)
    if user:
        c.username_pw_set(user, pw)
    try:
        if cafile:
            c.tls_set(ca_certs=cafile)
        else:
            c.tls_set(cert_reqs=ssl.CERT_REQUIRED)  # system trust store only
        c.connect(host, port, keepalive=5)
        c.loop_start()
        time.sleep(1.0)
        c.loop_stop()
        c.disconnect()
    except Exception as e:
        return "exception: %s" % type(e).__name__
    return rc["v"]


# 1. no credentials
r = try_connect(cafile=ca)
results.append(("anonymous client refused", r not in (0,), r))
# 2. untrusted server certificate
u, p = credentials("experiment")
r = try_connect(u, p, cafile=None)
results.append(("client without the REMAS CA cannot connect", r != 0, r))

# 3. ACL
got = []
sub = HostClient("experiment", ["kb/topology", "remas/event"], on_message=lambda c, u_, m: got.append((m.topic, m.payload)))
time.sleep(1.0)
got.clear()
os.environ.pop("REMAS_MQTT_USER", None)
green = HostClient("green")
marker = "acl-test-%d" % time.time_ns()
green.client.publish("kb/topology", json.dumps({"sender": "green", "content": {"marker": marker}}), qos=1)
green.client.publish("remas/event", json.dumps({"type": "acl_test", "marker": marker}), qos=1)
time.sleep(1.5)
forged = any(t == "kb/topology" and marker.encode() in pl for t, pl in got)
own = any(t == "remas/event" and marker.encode() in pl for t, pl in got)
results.append(("forged kb/topology from 'green' dropped", not forged, forged))
results.append(("'green' may publish its own topics", own, own))

ok = True
for name, passed, detail in results:
    print("%-48s %s  (%s)" % (name, "PASS" if passed else "FAIL", detail))
    ok = ok and passed
# machine-readable record for tools/analyze.py (macros sec/passed, sec/total)
os.makedirs(os.path.join(ROOT, "results"), exist_ok=True)
with open(os.path.join(ROOT, "results", "security.json"), "w") as f:
    json.dump({"passed": sum(1 for r in results if r[1]), "total": len(results),
               "checks": [{"name": n, "passed": bool(ps), "detail": str(d)} for n, ps, d in results]}, f, indent=1)
sys.exit(0 if ok else 1)
