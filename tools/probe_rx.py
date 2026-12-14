#!/usr/bin/env python3
"""UDP probe receiver: writes seq,tx_ns,rx_ns per packet (one-way delay valid when
sender and receiver share a clock, i.e. Mininet hosts on one machine)."""
import argparse
import socket
import struct
import time

ap = argparse.ArgumentParser()
ap.add_argument("--port", type=int, default=5000)
ap.add_argument("--out", required=True)
ap.add_argument("--duration", type=float, default=6.0)
a = ap.parse_args()

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
s.bind(("0.0.0.0", a.port))
s.settimeout(0.2)
rows = []
end = time.time() + a.duration
while time.time() < end:
    try:
        data, _ = s.recvfrom(65535)
    except socket.timeout:
        continue
    rx = time.time_ns()
    if len(data) >= 16:
        seq, tx = struct.unpack("!QQ", data[:16])
        rows.append((seq, tx, rx))
with open(a.out, "w") as f:
    f.write("seq,tx_ns,rx_ns\n")
    for r in rows:
        f.write("%d,%d,%d\n" % r)
