#!/usr/bin/env python3
"""Constant-rate UDP probe sender: payload = seq (u64) + tx time (u64 ns) + padding."""
import argparse
import socket
import struct
import time

ap = argparse.ArgumentParser()
ap.add_argument("--dst", required=True)
ap.add_argument("--port", type=int, default=5000)
ap.add_argument("--rate", type=float, default=1000.0, help="packets per second")
ap.add_argument("--duration", type=float, default=5.0)
ap.add_argument("--size", type=int, default=64, help="UDP payload bytes (>=16)")
a = ap.parse_args()

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
pad = b"\0" * max(0, a.size - 16)
interval = 1.0 / a.rate
n = int(a.duration * a.rate)
t0 = time.perf_counter() + 0.05
for seq in range(n):
    target = t0 + seq * interval
    d = target - time.perf_counter()
    if d > 0:
        time.sleep(d)  # no busy-waiting: keeps CPU free for the switches
    try:
        s.sendto(struct.pack("!QQ", seq, time.time_ns()) + pad, (a.dst, a.port))
    except OSError:
        pass  # e.g. transient ENETUNREACH; counted as loss by the receiver
