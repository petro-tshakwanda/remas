"""Southbound client used by the flow-builder agent.

Two transports (REMAS_SOUTHBOUND):
  rest : Ryu's stock ofctl_rest, one HTTP call per rule (the MSN baseline)
  bulk : the REMAS emitter's /remas/bulk endpoint: one HTTP call per update
         wave carrying every rule of the wave; the emitter sends the OpenFlow
         messages and answers only after an OpenFlow barrier on every switch
         touched, so "applied" means "installed in the switch".
Several Ryu instances can be listed (REMAS_RYU_REST="http://a:8080,http://b:8081");
the client fails over to the next one when an instance stops answering.
"""
from __future__ import annotations

import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

import requests

log = logging.getLogger("remas.ofctl")
REMAS_COOKIE = 0x52454D41  # "REMA"

REST_PATH = {
    "flow_add": "/stats/flowentry/add",
    "flow_del": "/stats/flowentry/delete_strict",
    "group_add": "/stats/groupentry/add",
    "group_mod": "/stats/groupentry/modify",
    "group_del": "/stats/groupentry/delete",
}


class OfCtl:
    def __init__(self, bases: str = None, workers: int = 8, mode: str = None):
        raw = bases or os.environ.get("REMAS_RYU_REST", "http://127.0.0.1:8080")
        self.bases = [b.strip().rstrip("/") for b in raw.split(",") if b.strip()]
        self.i = 0
        self.mode = (mode or os.environ.get("REMAS_SOUTHBOUND", "bulk")).lower()
        self.s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=workers, pool_maxsize=workers)
        self.s.mount("http://", adapter)
        self.s.mount("https://", adapter)
        self.pool = ThreadPoolExecutor(max_workers=workers)

    @property
    def base(self) -> str:
        return self.bases[self.i % len(self.bases)]

    def _failover(self, why):
        if len(self.bases) > 1:
            self.i = (self.i + 1) % len(self.bases)
            log.warning("southbound failover (%s) -> %s", why, self.base)

    def _request(self, method: str, path: str, body=None, timeout=5.0):
        last = None
        for _ in range(len(self.bases)):
            try:
                r = self.s.request(method, self.base + path, json=body, timeout=timeout)
                return r
            except requests.RequestException as e:
                last = e
                self._failover(str(e)[:80])
        raise last

    # ------------------------------------------------------------------ #
    def _post_rest(self, op: Dict) -> bool:
        try:
            r = self._request("POST", REST_PATH[op["kind"]], op["body"])
            if r.status_code != 200:
                log.warning("%s -> %s %s", op["kind"], r.status_code, r.text[:200])
            return r.status_code == 200
        except requests.RequestException as e:
            log.warning("%s failed: %s", op["kind"], e)
            return False

    def apply(self, ops: List[Dict]) -> int:
        """Apply one wave of independent operations; returns the number of failures."""
        if not ops:
            return 0
        if self.mode == "bulk":
            try:
                r = self._request("POST", "/remas/bulk", {"ops": ops, "barrier": True}, timeout=30)
                if r.status_code == 200:
                    return int(r.json().get("failures", 0))
                log.warning("bulk -> %s %s; falling back to per-rule REST", r.status_code, r.text[:200])
            except (requests.RequestException, ValueError) as e:
                log.warning("bulk failed (%s); falling back to per-rule REST", e)
        res = list(self.pool.map(self._post_rest, ops))
        return res.count(False)

    # ------------------------------------------------------------------ #
    def get(self, path: str):
        r = self._request("GET", path)
        r.raise_for_status()
        return r.json()

    def switches(self) -> List[int]:
        return [int(x) for x in self.get("/stats/switches")]

    def groupdesc(self, dpid: int) -> List[dict]:
        return self.get("/stats/groupdesc/%d" % dpid).get(str(dpid), [])

    def flows(self, dpid: int) -> List[dict]:
        """REMAS-owned flows of all tables (cookie filter)."""
        body = {"cookie": REMAS_COOKIE, "cookie_mask": 0xFFFFFFFF}
        r = self._request("POST", "/stats/flow/%d" % dpid, body)
        r.raise_for_status()
        return r.json().get(str(dpid), [])
