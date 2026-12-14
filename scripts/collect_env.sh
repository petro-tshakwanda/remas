#!/usr/bin/env bash
# Record the testbed description for Section 6.1 of the paper -> results/env.txt
cd "$(dirname "$0")/.."
mkdir -p results
{
  echo "date: $(date -Is)"
  echo "os: $(. /etc/os-release; echo "$PRETTY_NAME")"
  echo "kernel: $(uname -r)"
  echo "cpu: $(grep -m1 'model name' /proc/cpuinfo | cut -d: -f2 | xargs) x $(nproc) logical cores"
  echo "memory: $(free -h | awk '/Mem:/{print $2}')"
  echo "virtualisation: $(systemd-detect-virt 2>/dev/null || echo unknown)"
  echo "ovs: $(ovs-vsctl --version | head -1)"
  echo "ovs datapath module: $(lsmod | grep -q '^openvswitch' && echo loaded || echo not-loaded)"
  echo "mininet: $(mn --version 2>/dev/null)"
  echo "docker: $(docker --version 2>/dev/null)"
  echo "python3: $(python3 --version)"
  echo "ryu image: $(docker image inspect remas/ryu:4.34 --format '{{.Id}}' 2>/dev/null || echo n/a)"
  echo "agents image: $(docker image inspect remas/agents:latest --format '{{.Id}}' 2>/dev/null || echo n/a)"
  echo "git commit: $(git rev-parse HEAD 2>/dev/null || echo n/a)"
} | tee results/env.txt
