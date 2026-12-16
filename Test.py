#!/usr/bin/env python3
"""
NAPALM multi-vendor automation: Huawei VRP, Juniper Junos, Cisco IOS-XR,
Cisco NX-OS (and optionally Cisco IOS XE).

The connection logic is the one that worked for the Nexus switch, now applied
to every device:
    1. Check which TCP ports are open on the device.
    2. Try each NAPALM driver listed for it, in order, if its port is open.
    3. Fall back to plain Netmiko (SSH) if NAPALM cannot connect.
    4. Print a clear error for every method that fails, then continue with
       the next device.

Install:
    pip install napalm
    pip install napalm-huawei-vrp     # optional; community driver for Huawei VRP
                                      # (if missing, Netmiko is used for Huawei)

Device prerequisites:
    Junos   : set system services netconf ssh
    IOS-XR  : xml agent tty   (driver "iosxr", port 57777)
              or netconf-yang agent ssh (driver "iosxr_netconf", port 830)
    NX-OS   : SSH (default) for "nxos_ssh"; feature nxapi for "nxos"
    Huawei  : stelnet server enable + SSH user with privilege 15
    IOS XE  : SSH + local user with privilege 15

Usage:
    python3 napalm_multivendor_v2.py             # dry run (diff only)
    python3 napalm_multivendor_v2.py --commit    # apply candidate configs
"""

import argparse
import socket
import traceback
from pprint import pprint

from napalm import get_network_driver

# ---------------------------------------------------------------------------
# Inventory - change IPs / credentials to match your lab
#
#   methods      : NAPALM drivers to try in order -> (driver, tcp_port, optional_args)
#   config_key   : which CANDIDATE_CONFIG snippet to use
#   netmiko_type : Netmiko device_type used as the last-resort fallback
#   commands     : raw CLI commands to run and print
#   ssh_port     : port checked before the Netmiko fallback
#   enabled      : set False to skip a device
# ---------------------------------------------------------------------------
DEVICES = [
    {
        "name": "huawei-1",
        "hostname": "192.168.74.215",
        "username": "admin",
        "password": "Test@123",
        "enabled": True,
        "config_key": "huawei_vrp",
        "netmiko_type": "huawei",
        "ssh_port": 22,
        "commands": ["display version", "display ip interface brief"],
        "methods": [
            ("huawei_vrp", 22, {}),
        ],
    },
    {
        "name": "nxos-1",
        "hostname": "192.168.74.216",
        "username": "admin",
        "password": "Test@123",
        "enabled": True,
        "config_key": "nxos",
        "netmiko_type": "cisco_nxos",
        "ssh_port": 22,
        "commands": ["show version", "show ip interface brief"],
        "methods": [
            ("nxos_ssh", 22, {"port": 22}),
            ("nxos", 443, {"port": 443, "nxos_protocol": "https", "verify": False}),
        ],
    },
    {
        "name": "junos-1",
        "hostname": "192.168.100.52",
        "username": "admin",
        "password": "admin123",
        "enabled": True,
        "config_key": "junos",
        "netmiko_type": "juniper_junos",
        "ssh_port": 22,
        "commands": ["show version", "show interfaces terse"],
        "methods": [
            ("junos", 830, {"port": 830}),
        ],
    },
    {
        "name": "iosxr-1",
        "hostname": "192.168.100.53",
        "username": "admin",
        "password": "admin123",
        "enabled": True,
        "config_key": "iosxr",
        "netmiko_type": "cisco_xr",
        "ssh_port": 22,
        "commands": ["show version", "show ipv4 interface brief"],
        "methods": [
            ("iosxr", 57777, {"port": 57777}),
            ("iosxr_netconf", 830, {"port": 830}),
        ],
    },
    {
        "name": "iosxe-1",
        "hostname": "192.168.74.217",           # placeholder - change to your router IP
        "username": "admin",
        "password": "Test@123",
        "enabled": True,
        "config_key": "ios",
        "netmiko_type": "cisco_ios",
        "ssh_port": 22,
        "commands": ["show version", "show ip interface brief"],
        "methods": [
            ("ios", 22, {}),
        ],
    },
]

# ---------------------------------------------------------------------------
# Vendor-specific candidate configs (loopback example)
# ---------------------------------------------------------------------------
CANDIDATE_CONFIG = {
    "huawei_vrp": """interface LoopBack10
 description TEST
 ip address 10.10.10.1 255.255.255.0
""",
    # Junos: "set" style lines are merged with load_merge_candidate
    "junos": """set interfaces lo0 unit 10 description TEST
set interfaces lo0 unit 10 family inet address 10.10.10.1/24
""",
    "iosxr": """interface Loopback10
 description TEST
 ipv4 address 10.10.10.1 255.255.255.0
""",
    "nxos": """interface loopback10
  description TEST
  ip address 10.10.10.1/24
""",
    "ios": """interface Loopback10
 description TEST
 ip address 10.10.10.1 255.255.255.0
""",
}

GETTERS = ["get_facts", "get_interfaces", "get_interfaces_ip"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def banner(text):
    print("=" * 70)
    print(text)
    print("=" * 70)


def port_open(host, port, timeout=5):
    """Return True if a TCP connection to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def get_safely(device, getter, name):
    """Call a NAPALM getter; one unsupported getter must not stop the script."""
    print(f"\n--- {name}: {getter}() ---")
    try:
        pprint(getattr(device, getter)())
    except Exception as exc:
        print(f"Not available: {exc}")


def backup_config(device, name):
    """Save running config to <name>_backup.cfg"""
    try:
        running = device.get_config()["running"]
        filename = f"{name}_backup.cfg"
        with open(filename, "w") as f:
            f.write(running)
        print(f"\n[{name}] running config saved to {filename}")
    except Exception as exc:
        print(f"\n[{name}] Backup not available: {exc}")


def push_config(device, name, config_key, commit=False):
    """Merge candidate -> diff -> (optionally) commit, rollback on error."""
    print(f"\n--- {name}: CONFIG PUSH ---")
    try:
        device.load_merge_candidate(config=CANDIDATE_CONFIG[config_key])
        diff = device.compare_config()
    except Exception as exc:
        print(f"[{name}] Could not load candidate config: {exc}")
        return

    if not diff:
        print(f"[{name}] No changes required.")
        device.discard_config()
        return

    print(f"[{name}] Config diff:\n{diff}")

    if not commit:
        print(f"[{name}] Dry run - discarding candidate (use --commit to apply).")
        device.discard_config()
        return

    try:
        device.commit_config()
        print(f"[{name}] Commit OK.")
    except Exception as exc:
        print(f"[{name}] Commit failed: {exc} -> rolling back")
        device.rollback()


# ---------------------------------------------------------------------------
# Connection methods
# ---------------------------------------------------------------------------
def run_napalm(dev, driver_name, optional_args, commit):
    """Connect with one NAPALM driver and collect data. Returns True on success."""
    name = dev["name"]
    driver = get_network_driver(driver_name)        # may raise ModuleImportError
    device = driver(
        hostname=dev["hostname"],
        username=dev["username"],
        password=dev["password"],
        timeout=60,
        optional_args=optional_args,
    )

    try:
        print(f"Connecting with NAPALM driver '{driver_name}' ...")
        device.open()
        print("Connected (NAPALM).")

        # 1) Raw CLI output: exactly what you see on the device
        output = device.cli(dev["commands"])
        for cmd in dev["commands"]:
            print(f"\n--- {name}: {cmd} ---")
            print(output[cmd])

        # 2) Structured data
        for getter in GETTERS:
            get_safely(device, getter, name)

        # 3) Backup and config push
        backup_config(device, name)
        push_config(device, name, dev["config_key"], commit=commit)
        return True
    finally:
        try:
            device.close()
        except Exception:
            pass


def run_netmiko(dev):
    """Last resort: plain SSH with Netmiko (installed together with NAPALM)."""
    from netmiko import ConnectHandler

    name = dev["name"]
    print(f"Connecting with Netmiko ({dev['netmiko_type']}) ...")
    conn = ConnectHandler(
        device_type=dev["netmiko_type"],
        host=dev["hostname"],
        username=dev["username"],
        password=dev["password"],
        timeout=60,
    )
    try:
        print("Connected (Netmiko fallback, read-only).")
        for cmd in dev["commands"]:
            print(f"\n--- {name}: {cmd} ---")
            print(conn.send_command(cmd))
        return True
    finally:
        conn.disconnect()


# ---------------------------------------------------------------------------
# Per-device logic
# ---------------------------------------------------------------------------
def process_device(dev, commit):
    name = dev["name"]
    banner(f"{name} ({dev['hostname']})")

    # Step 1: which ports answer?
    ports_to_check = {p for _, p, _ in dev["methods"]} | {dev["ssh_port"]}
    open_ports = {}
    for port in sorted(ports_to_check):
        open_ports[port] = port_open(dev["hostname"], port)
        state = "OPEN" if open_ports[port] else "closed / unreachable"
        print(f"TCP {port}: {state}")
    print()

    if not any(open_ports.values()):
        print(f"[{name}] No management port answers. Check the IP address, ping, "
              "VM network mode and the device's management interface/route.\n")
        return

    # Step 2: NAPALM drivers in order
    for driver_name, port, optional_args in dev["methods"]:
        if not open_ports.get(port):
            print(f"Skipping '{driver_name}': TCP {port} is not open.\n")
            continue
        try:
            if run_napalm(dev, driver_name, optional_args, commit):
                return
        except Exception as exc:
            if "Cannot import" in str(exc):
                print(f"Driver '{driver_name}' is not installed "
                      f"(pip install napalm-{driver_name.replace('_', '-')}).\n")
            else:
                print(f"\n'{driver_name}' failed:")
                traceback.print_exc()
                print()

    # Step 3: Netmiko fallback
    if open_ports.get(dev["ssh_port"]):
        try:
            if run_netmiko(dev):
                return
        except Exception:
            print(f"\nNetmiko failed for {name}:")
            traceback.print_exc()

    print(f"\n[{name}] All methods failed. Read the errors above "
          "(login failure, timeout, algorithm mismatch).\n")


def main(commit=False):
    for dev in DEVICES:
        if not dev.get("enabled", True):
            print(f"\n[{dev['name']}] disabled in inventory - skipping.")
            continue
        print()
        try:
            process_device(dev, commit)
        except Exception:
            print(f"[{dev['name']}] Unexpected error:")
            traceback.print_exc()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NAPALM multi-vendor automation")
    parser.add_argument("--commit", action="store_true",
                        help="apply candidate configs instead of a dry run")
    args = parser.parse_args()
    main(commit=args.commit)