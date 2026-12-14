#!/usr/bin/env bash
# One-time setup of an Ubuntu 22.04 / 24.04 machine (bare metal or VM) for REMAS.
#   chmod +x scripts/*.sh && sudo scripts/setup_ubuntu.sh
# Installs: Mininet, Open vSwitch (kernel datapath), Mosquitto (binary only, its
# system service is disabled so that it cannot hold port 1883), Docker Engine +
# compose plugin, and the Python packages used by experiments and analysis.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run with sudo"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y mininet openvswitch-switch iperf iperf3 ethtool curl git python3-pip python3-venv \
                   mosquitto mosquitto-clients openssl ca-certificates iproute2 kmod
systemctl enable --now openvswitch-switch
# the REMAS brokers are started by Docker or scripts/run_native.sh, never by systemd
systemctl disable --now mosquitto 2>/dev/null || true
# OVS kernel datapath (needed for E3 queues and silent-failure injection)
modprobe openvswitch || echo "WARNING: openvswitch kernel module not available (use XARGS=--userspace)"
# Python packages for the experiment and analysis scripts (run as root with the system python3)
PIP="python3 -m pip install"
$PIP --help | grep -q break-system-packages && PIP="$PIP --break-system-packages"
$PIP "paho-mqtt==1.6.1" "networkx>=2.8" requests pyyaml matplotlib scipy
# Docker Engine + compose plugin (official convenience script)
if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sh
fi
usermod -aG docker "${SUDO_USER:-$USER}" || true
# Mininet sanity check (kernel datapath)
mn --test pingall --topo single,2 >/dev/null 2>&1 && echo "Mininet OK" || echo "Mininet test failed - see 'sudo mn --test pingall'"
mn -c >/dev/null 2>&1 || true
echo "Setup finished. Log out and in again so that 'docker' works without sudo."
