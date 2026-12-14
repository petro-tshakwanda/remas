"""MQTT agent bus with an ACL-like JSON envelope, broker fail-over and security.

Envelope (after the FIPA Agent Communication Language message structure):
  {"performative": INFORM|REQUEST|PROPOSE|ACCEPT|REJECT|FAILURE,
   "sender": agent_id, "role": role, "ts": time_ns, "content": {...}}

Messages are handed to a single worker thread so that heavy computation never
blocks the MQTT network loop (heartbeats keep flowing while an agent computes).

Broker fail-over: REMAS_MQTT_HOSTS="host:port,host:port" lists brokers in
order of preference.  When the session to the current broker is lost, the bus
connects to the next one, re-subscribes, and calls the agent's reconnect
hooks, which re-publish the retained knowledge the agent owns, so a fresh
standby broker is rebuilt from the agents themselves.
Security: REMAS_MQTT_USER / REMAS_MQTT_PASS (per-agent credentials, matched by
the broker's access-control list) and REMAS_MQTT_CA (TLS, server verified).
"""
from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from typing import Callable, List, Tuple

import paho.mqtt.client as mqtt

log = logging.getLogger("remas.bus")


def now_ns() -> int:
    return time.time_ns()


def broker_list() -> List[Tuple[str, int]]:
    raw = os.environ.get("REMAS_MQTT_HOSTS") or "127.0.0.1:1883,127.0.0.1:1884"
    out = []
    for h in raw.split(","):
        h = h.strip()
        if h:
            host, _, port = h.partition(":")
            out.append((host, int(port or 1883)))
    return out


def credentials(role: str):
    """Per-role credentials: REMAS_MQTT_PASSDIR/<role> holds the password of MQTT
    user <role> (the broker's ACL grants each role only its own topics);
    REMAS_MQTT_USER / REMAS_MQTT_PASS override."""
    if os.environ.get("REMAS_MQTT_USER"):
        return os.environ["REMAS_MQTT_USER"], os.environ.get("REMAS_MQTT_PASS")
    d = os.environ.get("REMAS_MQTT_PASSDIR")
    if d and os.path.exists(os.path.join(d, role)):
        with open(os.path.join(d, role)) as f:
            return role, f.read().strip()
    return None, None


class Bus:
    def __init__(self, agent_id: str, role: str, will_topic: str = None, will_payload: dict = None):
        self.agent_id, self.role = agent_id, role
        self.brokers = broker_list()
        self.bi = 0
        self.will = (will_topic, will_payload)
        self._subs: List[Tuple[str, Callable]] = []
        self._q: "queue.Queue" = queue.Queue()
        self._connected = threading.Event()
        self._reconnect_hooks: List[Callable[[], None]] = []
        self._ever_connected = False
        self._lock = threading.Lock()
        self._failing_over = False
        self.client = None
        self._worker = threading.Thread(target=self._work, daemon=True, name="bus-worker")

    # ------------------------------------------------------------------ #
    def _make_client(self):
        c = mqtt.Client(client_id="%s-%d" % (self.agent_id, os.getpid()), clean_session=True)
        user, pw = credentials(self.role)
        if user:
            c.username_pw_set(user, pw)
        if os.environ.get("REMAS_MQTT_CA"):
            c.tls_set(ca_certs=os.environ["REMAS_MQTT_CA"])
        if self.will[0]:
            c.will_set(self.will[0], json.dumps(self.will[1] or {}), qos=1, retain=False)
        c.on_connect = self._on_connect
        c.on_message = self._on_message
        c.on_disconnect = self._on_disconnect
        return c

    def _connect_any(self, deadline: float):
        while True:
            host, port = self.brokers[self.bi % len(self.brokers)]
            c = self._make_client()
            try:
                c.connect(host, port, keepalive=5)
                self.client = c  # before the network loop runs on_connect, which publishes
                c.loop_start()
                log.info("connected to broker %s:%d", host, port)
                return
            except OSError as e:
                log.warning("broker %s:%d unavailable (%s)", host, port, e)
                self.bi += 1
                if time.time() > deadline:
                    raise
                time.sleep(0.2)

    def start(self, timeout: float = 60.0):
        self._connect_any(time.time() + timeout)
        self._worker.start()
        self._connected.wait(timeout)

    def on_reconnect(self, hook: Callable[[], None]):
        """Register a hook run after every re-connection (not the first one)."""
        self._reconnect_hooks.append(hook)

    def _on_connect(self, client, userdata, flags, rc):
        if rc != 0:
            log.warning("broker refused the connection (rc=%s)", rc)
            return
        for topic, _ in self._subs:
            client.subscribe(topic, qos=1)
        first = not self._ever_connected
        self._ever_connected = True
        self._connected.set()
        if not first:
            self.event("bus_reconnected", broker="%s:%d" % self.brokers[self.bi % len(self.brokers)])
            for h in self._reconnect_hooks:
                threading.Thread(target=self._safe, args=(h,), daemon=True).start()

    @staticmethod
    def _safe(h):
        try:
            h()
        except Exception:
            log.exception("reconnect hook failed")

    def _on_disconnect(self, client, userdata, rc):
        if rc == 0 or client is not self.client:
            return
        self._connected.clear()
        with self._lock:
            if self._failing_over:
                return
            self._failing_over = True
        threading.Thread(target=self._failover, args=(client,), daemon=True).start()

    def _failover(self, old):
        try:
            old.loop_stop()
        except Exception:
            pass
        # try the next broker first; come back to the old one if it is alive again
        self.bi += 1
        try:
            self._connect_any(time.time() + 3600)
        finally:
            with self._lock:
                self._failing_over = False

    def subscribe(self, topic: str, cb: Callable[[str, dict], None]):
        self._subs.append((topic, cb))
        if self._connected.is_set() and self.client is not None:
            self.client.subscribe(topic, qos=1)

    def _on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode() or "{}")
        except ValueError:
            return
        if msg.topic.startswith("remas/fault/"):
            self._dispatch(msg.topic, data)  # fault injection must not wait behind work
            return
        self._q.put((msg.topic, data))

    def _work(self):
        while True:
            topic, data = self._q.get()
            self._dispatch(topic, data)

    def _dispatch(self, topic, data):
        for pattern, cb in self._subs:
            if mqtt.topic_matches_sub(pattern, topic):
                try:
                    cb(topic, data)
                except Exception:  # keep the agent alive
                    log.exception("handler for %s failed", topic)

    # ------------------------------------------------------------------ #
    def envelope(self, content: dict, performative: str = "INFORM") -> dict:
        return {"performative": performative, "sender": self.agent_id, "role": self.role,
                "ts": now_ns(), "content": content}

    def _pub(self, topic, payload, qos, retain):
        c = self.client
        if c is None:
            return None
        return c.publish(topic, payload, qos=qos, retain=retain)

    def publish(self, topic: str, content: dict, performative: str = "INFORM", retain: bool = False, qos: int = 1):
        return self._pub(topic, json.dumps(self.envelope(content, performative)), qos, retain)

    def publish_raw(self, topic: str, payload: dict, retain: bool = False, qos: int = 0):
        return self._pub(topic, json.dumps(payload), qos, retain)

    def event(self, etype: str, **kw):
        """Structured, timestamped event used by the experiment recorder."""
        kw.update({"type": etype, "agent": self.agent_id, "role": self.role, "ts": now_ns()})
        return self._pub("remas/event", json.dumps(kw), 1, False)

    def explain(self, text: str, **kw):
        """Human-readable rationale for operators (Industry 5.0 human-centricity)."""
        kw.update({"agent": self.agent_id, "role": self.role, "ts": now_ns(), "text": text})
        return self._pub("remas/explain", json.dumps(kw), 0, False)
