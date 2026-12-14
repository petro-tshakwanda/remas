"""MQTT client for host-side tools (experiments, remasctl): reads ./.env, uses
the same broker list, credentials and TLS settings as the agents, and fails
over to the next broker when the current one disappears."""
from __future__ import annotations

import json
import os
import threading
import time

import paho.mqtt.client as mqtt

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_dotenv(path: str = None):
    path = path or os.path.join(ROOT, ".env")
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_dotenv()
# host-side paths of the secrets (the agents' paths are container paths)
if os.environ.get("REMAS_HOST_PASSDIR"):
    os.environ["REMAS_MQTT_PASSDIR"] = os.environ["REMAS_HOST_PASSDIR"]
if os.environ.get("REMAS_HOST_CA"):
    os.environ["REMAS_MQTT_CA"] = os.environ["REMAS_HOST_CA"]

from .bus import broker_list, credentials  # noqa: E402


_SEQ = 0


class HostClient:
    """pin=(host, port): stay on that broker (reconnecting to it in the
    background) instead of failing over; used to listen on every broker."""

    def __init__(self, role: str, topics=(), on_message=None, pin=None):
        self.role, self.topics, self.cb = role, list(topics), on_message
        self.brokers = broker_list()
        self.bi = 0
        self.client = None
        self._lock = threading.Lock()
        if pin is not None:
            self.client = self._make()
            self.client.on_disconnect = None
            self.client.connect_async(pin[0], pin[1], keepalive=5)
            self.client.reconnect_delay_set(min_delay=0.05, max_delay=0.5)
            self.client.loop_start()
        else:
            self._connect_any()

    def _make(self):
        global _SEQ
        _SEQ += 1
        c = mqtt.Client(client_id="%s-%d-%d-%d" % (self.role, os.getpid(), _SEQ, int(time.time() * 1000) % 100000))
        user, pw = credentials(self.role)
        if user:
            c.username_pw_set(user, pw)
        if os.environ.get("REMAS_MQTT_CA"):
            c.tls_set(ca_certs=os.environ["REMAS_MQTT_CA"])
        c.on_connect = lambda cl, u, f, rc: [cl.subscribe(t, qos=1) for t in self.topics]
        if self.cb:
            c.on_message = self.cb
        c.on_disconnect = self._on_disconnect
        return c

    def _connect_any(self, timeout=60):
        t0 = time.time()
        while True:
            host, port = self.brokers[self.bi % len(self.brokers)]
            c = self._make()
            try:
                c.connect(host, port, keepalive=5)
                self.client = c
                c.loop_start()
                return
            except OSError:
                self.bi += 1
                if time.time() - t0 > timeout:
                    raise
                time.sleep(0.2)

    def _on_disconnect(self, client, userdata, rc):
        if rc == 0 or client is not self.client:
            return

        def fo():
            with self._lock:
                try:
                    client.loop_stop()
                except Exception:
                    pass
                self.bi += 1
                self._connect_any(timeout=3600)
        threading.Thread(target=fo, daemon=True).start()

    def publish(self, topic, content, retain=False, performative="REQUEST"):
        env = {"performative": performative, "sender": self.role, "role": self.role,
               "ts": time.time_ns(), "content": content}
        info = self.client.publish(topic, json.dumps(env), qos=1, retain=retain)
        info.wait_for_publish(timeout=5)
        return info

    def close(self):
        try:
            self.client.disconnect()
            self.client.loop_stop()
        except Exception:
            pass
