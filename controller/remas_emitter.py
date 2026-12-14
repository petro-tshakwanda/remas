"""REMAS southbound gateway for Ryu (the 'ofp_emitter' of the MSN architecture).

Run with:
  ryu-manager --observe-links ryu.app.ofctl_rest controller/remas_emitter.py
A second, independent instance (switches connect to both):
  ryu-manager --observe-links --ofp-tcp-listen-port 6654 --wsapi-port 8081 \
              ryu.app.ofctl_rest controller/remas_emitter.py

Responsibilities (deliberately minimal - all intelligence lives in agents):
  * installs the two-table base pipeline on every switch
      table 0: host learning + tag rules of backup paths (written by agents)
      table 1: forwarding (written by the REMAS flow-builder agent)
  * publishes switch/link/port/host events on MQTT topics sdn/event/<type>
  * offers POST /remas/bulk: many flow/group operations in one HTTP call,
    acknowledged only after an OpenFlow barrier on every switch touched
Environment:
  REMAS_MQTT_HOSTS   comma list host:port, tried in order (broker fail-over)
  REMAS_MQTT_USER / REMAS_MQTT_PASS / REMAS_MQTT_CA   credentials and TLS CA
  REMAS_EMITTER_ID   name of this instance in event envelopes
"""
import json
import os
import time

import paho.mqtt.client as mqtt
from ryu.app.wsgi import ControllerBase, Response, WSGIApplication, route
from ryu.base import app_manager
from ryu.controller import ofp_event
from ryu.controller.handler import CONFIG_DISPATCHER, DEAD_DISPATCHER, MAIN_DISPATCHER, set_ev_cls
from ryu.lib import hub
from ryu.lib import ofctl_v1_3
from ryu.lib.packet import ethernet, ether_types, ipv4, packet
from ryu.ofproto import ofproto_v1_3
from ryu.topology import api as topo_api
from ryu.topology import event as topo_event

APP_KEY = "remas_emitter_app"


def _hosts():
    raw = os.environ.get("REMAS_MQTT_HOSTS") or "127.0.0.1:1883,127.0.0.1:1884"
    out = []
    for h in raw.split(","):
        h = h.strip()
        if h:
            host, _, port = h.partition(":")
            out.append((host, int(port or 1883)))
    return out


class RemasEmitter(app_manager.RyuApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]
    _CONTEXTS = {"wsgi": WSGIApplication}

    def __init__(self, *args, **kwargs):
        super(RemasEmitter, self).__init__(*args, **kwargs)
        self.instance = os.environ.get("REMAS_EMITTER_ID", "ryu-emitter-%d" % os.getpid())
        self.brokers = _hosts()
        self.bi = 0
        self.mq = None
        self.connected = False
        self.learned = {}       # (dpid, in_port, mac) -> ip
        self.dps = {}
        self.barriers = {}      # xid -> hub.Event
        self.errors = {}        # dpid -> error count while a bulk call is open
        self._snap_requested = False
        wsgi = kwargs["wsgi"]
        wsgi.register(BulkController, {APP_KEY: self})
        hub.spawn(self._mqtt_loop)
        hub.spawn(self._heartbeat)

    # ------------------------------------------------------------------ #
    # Event-source election support: heartbeat + on-demand snapshot
    # ------------------------------------------------------------------ #
    def _heartbeat(self):
        while True:
            if self.connected:
                try:
                    self.mq.publish("remas/hb/emitter/%s" % self.instance,
                                    json.dumps({"id": self.instance, "ts": time.time_ns()}), qos=0)
                except Exception:
                    pass
            hub.sleep(0.1)

    def snapshot(self):
        """Everything this controller currently knows, as one event."""
        switches, down = [], []
        for dpid, dp in list(self.dps.items()):
            switches.append(dpid)
            for pno, pt in (dp.ports or {}).items():
                if pno > dp.ofproto.OFPP_MAX:
                    continue
                st = pt.state
                if (st & dp.ofproto.OFPPS_LINK_DOWN) or not (st & dp.ofproto.OFPPS_LIVE):
                    down.append([dpid, pno])
        links = [[l.src.dpid, l.src.port_no, l.dst.dpid, l.dst.port_no] for l in topo_api.get_link(self, None)]
        hosts = [{"dpid": k[0], "port": k[1], "mac": k[2], "ip": ip} for k, ip in self.learned.items()]
        self.pub("snapshot", {"switches": switches, "links": links, "hosts": hosts, "down_ports": down})
    # MQTT plumbing (driven from a Ryu green thread, no OS threads)
    # ------------------------------------------------------------------ #
    def _new_client(self):
        c = mqtt.Client(client_id="%s-%d" % (self.instance, os.getpid()))
        if os.environ.get("REMAS_MQTT_USER"):
            c.username_pw_set(os.environ["REMAS_MQTT_USER"], os.environ.get("REMAS_MQTT_PASS"))
        if os.environ.get("REMAS_MQTT_CA"):
            c.tls_set(ca_certs=os.environ["REMAS_MQTT_CA"])
        return c

    def _on_message(self, client, userdata, msg):
        # sdn/cmd/snapshot[/<instance>]: publish a full snapshot
        parts = msg.topic.split("/")
        if len(parts) == 3 or parts[3] == self.instance:
            self._snap_requested = True

    def _connect_any(self):
        while True:
            host, port = self.brokers[self.bi % len(self.brokers)]
            try:
                self.mq = self._new_client()
                self.mq.on_message = self._on_message
                self.mq.connect(host, port, keepalive=5)
                self.mq.subscribe("sdn/cmd/snapshot/#", qos=1)
                self.connected = True
                self.logger.info("REMAS emitter connected to MQTT %s:%d", host, port)
                return
            except Exception as e:
                self.logger.warning("MQTT %s:%d unavailable (%s)", host, port, e)
                self.bi += 1
                hub.sleep(0.2)

    def _mqtt_loop(self):
        self._connect_any()
        while True:
            try:
                rc = self.mq.loop(timeout=0.01)
            except Exception as e:
                rc = -1
                self.logger.warning("MQTT loop error: %s", e)
            if rc not in (0, None):
                self.connected = False
                self.logger.warning("MQTT connection lost (rc=%s); failing over", rc)
                self.bi += 1
                self._connect_any()
            if self._snap_requested:
                self._snap_requested = False
                try:
                    self.snapshot()
                except Exception as e:
                    self.logger.warning("snapshot failed: %s", e)
            hub.sleep(0.002)

    def pub(self, etype, content):
        if not self.connected:
            return
        env = {"performative": "INFORM", "sender": self.instance, "role": "emitter",
               "ts": time.time_ns(), "content": content}
        try:
            self.mq.publish("sdn/event/" + etype, json.dumps(env), qos=1)
        except Exception as e:
            self.logger.warning("publish failed: %s", e)

    # ------------------------------------------------------------------ #
    # Base pipeline
    # ------------------------------------------------------------------ #
    @staticmethod
    def add_flow(dp, table, prio, match, actions=None, goto=None):
        ofp, p = dp.ofproto, dp.ofproto_parser
        inst = []
        if actions:
            inst.append(p.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, actions))
        if goto is not None:
            inst.append(p.OFPInstructionGotoTable(goto))
        dp.send_msg(p.OFPFlowMod(datapath=dp, table_id=table, priority=prio, match=match, instructions=inst))

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features(self, ev):
        dp = ev.msg.datapath
        ofp, p = dp.ofproto, dp.ofproto_parser
        self.dps[dp.id] = dp
        # a (re)connecting switch may have empty tables: forget what we learned on it
        self.learned = {k: v for k, v in self.learned.items() if k[0] != dp.id}
        # table 0: copy unknown sources to the controller, then continue to table 1
        self.add_flow(dp, 0, 0, p.OFPMatch(), [p.OFPActionOutput(ofp.OFPP_CONTROLLER, 128)], goto=1)
        # table 0: silence IPv6 chatter generated by Mininet hosts
        self.add_flow(dp, 0, 100, p.OFPMatch(eth_type=ether_types.ETH_TYPE_IPV6), [])
        # table 1: unknown destination -> drop (no flooding: loop-free in meshed topologies)
        self.add_flow(dp, 1, 0, p.OFPMatch(), [])

    @set_ev_cls(ofp_event.EventOFPStateChange, [MAIN_DISPATCHER, DEAD_DISPATCHER])
    def state_change(self, ev):
        dp = ev.datapath
        if ev.state == MAIN_DISPATCHER and dp.id is not None:
            self.dps[dp.id] = dp
        elif ev.state == DEAD_DISPATCHER and dp.id is not None and self.dps.get(dp.id) is dp:
            del self.dps[dp.id]  # only if no newer connection of that switch replaced it

    # ------------------------------------------------------------------ #
    # Topology events
    # ------------------------------------------------------------------ #
    @set_ev_cls(topo_event.EventSwitchEnter)
    def switch_enter(self, ev):
        sw = ev.switch
        self.pub("switch_enter", {"dpid": sw.dp.id, "ports": [pt.port_no for pt in sw.ports]})

    @set_ev_cls(topo_event.EventSwitchLeave)
    def switch_leave(self, ev):
        self.pub("switch_leave", {"dpid": ev.switch.dp.id})

    @set_ev_cls(topo_event.EventLinkAdd)
    def link_add(self, ev):
        l = ev.link
        dp = self.dps.get(l.src.dpid)
        if dp is not None:  # transit port: no more copies to the controller
            p = dp.ofproto_parser
            self.add_flow(dp, 0, 50, p.OFPMatch(in_port=l.src.port_no), goto=1)
        self.pub("link_add", {"src": l.src.dpid, "src_port": l.src.port_no,
                              "dst": l.dst.dpid, "dst_port": l.dst.port_no})

    @set_ev_cls(topo_event.EventLinkDelete)
    def link_delete(self, ev):
        l = ev.link
        self.pub("link_delete", {"src": l.src.dpid, "src_port": l.src.port_no,
                                 "dst": l.dst.dpid, "dst_port": l.dst.port_no})

    @set_ev_cls(ofp_event.EventOFPPortStatus, MAIN_DISPATCHER)
    def port_status(self, ev):
        msg = ev.msg
        ofp = msg.datapath.ofproto
        reason = {ofp.OFPPR_ADD: "add", ofp.OFPPR_DELETE: "delete", ofp.OFPPR_MODIFY: "modify"}.get(msg.reason, "?")
        st = msg.desc.state
        # LINK_DOWN = no carrier; LIVE cleared = not usable for fast failover
        # (e.g. a BFD session went down on a link whose carrier is still up)
        self.pub("port_status", {"dpid": msg.datapath.id, "port": msg.desc.port_no, "reason": reason,
                                 "link_down": bool(st & ofp.OFPPS_LINK_DOWN), "live": bool(st & ofp.OFPPS_LIVE)})

    # ------------------------------------------------------------------ #
    # Host learning
    # ------------------------------------------------------------------ #
    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def packet_in(self, ev):
        msg = ev.msg
        if msg.table_id != 0:
            return
        dp = msg.datapath
        pkt = packet.Packet(msg.data)
        eth = pkt.get_protocol(ethernet.ethernet)
        if eth is None or eth.ethertype != ether_types.ETH_TYPE_IP:
            return
        ip = pkt.get_protocol(ipv4.ipv4)
        in_port = msg.match["in_port"]
        key = (dp.id, in_port, eth.src)
        if self.learned.get(key) == ip.src:
            return
        self.learned[key] = ip.src
        p = dp.ofproto_parser
        # stop copying this source to the controller
        self.add_flow(dp, 0, 10, p.OFPMatch(in_port=in_port, eth_src=eth.src), goto=1)
        self.pub("host_seen", {"dpid": dp.id, "port": in_port, "mac": eth.src, "ip": ip.src})

    # ------------------------------------------------------------------ #
    # Bulk southbound
    # ------------------------------------------------------------------ #
    @set_ev_cls(ofp_event.EventOFPBarrierReply, MAIN_DISPATCHER)
    def barrier_reply(self, ev):
        e = self.barriers.pop(ev.msg.xid, None)
        if e is not None:
            e.set()

    @set_ev_cls(ofp_event.EventOFPErrorMsg, MAIN_DISPATCHER)
    def of_error(self, ev):
        dpid = ev.msg.datapath.id
        if dpid in self.errors:
            self.errors[dpid] += 1
        self.logger.warning("OpenFlow error from %s: type=%s code=%s", dpid, ev.msg.type, ev.msg.code)

    def bulk(self, ops, barrier=True):
        t0 = time.time()
        touched, failures, applied = set(), 0, 0
        for op in ops:
            body = op.get("body", {})
            dp = self.dps.get(int(body.get("dpid", -1)))
            if dp is None:
                failures += 1
                continue
            ofp = dp.ofproto
            self.errors.setdefault(dp.id, 0)
            kind = op.get("kind")
            try:
                if kind == "flow_add":
                    ofctl_v1_3.mod_flow_entry(dp, body, ofp.OFPFC_ADD)
                elif kind == "flow_del":
                    ofctl_v1_3.mod_flow_entry(dp, body, ofp.OFPFC_DELETE_STRICT)
                elif kind == "group_add":
                    ofctl_v1_3.mod_group_entry(dp, body, ofp.OFPGC_ADD)
                elif kind == "group_mod":
                    ofctl_v1_3.mod_group_entry(dp, body, ofp.OFPGC_MODIFY)
                elif kind == "group_del":
                    ofctl_v1_3.mod_group_entry(dp, body, ofp.OFPGC_DELETE)
                else:
                    failures += 1
                    continue
                touched.add(dp.id)
                applied += 1
            except Exception as e:
                self.logger.warning("bulk op %s failed: %s", kind, e)
                failures += 1
        timeouts = 0
        if barrier:
            waits = []
            for dpid in touched:
                dp = self.dps.get(dpid)
                if dp is None:
                    continue
                req = dp.ofproto_parser.OFPBarrierRequest(dp)
                dp.set_xid(req)
                ev = hub.Event()
                self.barriers[req.xid] = ev
                dp.send_msg(req)
                waits.append((req.xid, ev))
            deadline = time.time() + 5.0
            for xid, ev in waits:
                if not ev.wait(timeout=max(0.0, deadline - time.time())):
                    timeouts += 1
                    self.barriers.pop(xid, None)
        for dpid in touched:
            failures += self.errors.pop(dpid, 0)
        return {"applied": applied, "failures": failures + timeouts, "barrier_timeouts": timeouts,
                "switches": len(touched), "ms": (time.time() - t0) * 1e3}


class BulkController(ControllerBase):
    def __init__(self, req, link, data, **config):
        super(BulkController, self).__init__(req, link, data, **config)
        self.app = data[APP_KEY]

    @route("remas", "/remas/bulk", methods=["POST"])
    def bulk(self, req, **kwargs):
        try:
            body = json.loads(req.body.decode() if isinstance(req.body, bytes) else req.body)
        except ValueError:
            return Response(status=400, body="invalid JSON")
        res = self.app.bulk(body.get("ops", []), bool(body.get("barrier", True)))
        return Response(content_type="application/json", body=json.dumps(res).encode())
