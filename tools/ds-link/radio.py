#!/usr/bin/env python3
"""Linux radio setup for the melonDS DS Link desktop bridge."""

import argparse
from pathlib import Path
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time

from live_radio import LiveRadio, is_minigames_lobby

IW = shutil.which("iw") or "/usr/sbin/iw"
NMCLI = shutil.which("nmcli") or "/usr/bin/nmcli"
IP = shutil.which("ip") or "/usr/sbin/ip"
REPLY = bytes.fromhex("0309bf000010")
RADIOTAP = struct.pack("<BBHIBxH", 0, 0, 12, 0x8004, 4, 0x0008)

def config_text(acl, device, lobby, control=None):
    interval, vendor = lobby
    ssid = bytes.fromhex(vendor)[14:20] + bytes(26)
    # For multi-stage minigames, only the emulator's live beacons advertise
    # Nintendo information. The underlying AP still handles association.
    control_config = f"ctrl_interface={control}\n" if control else f"vendor_elements={vendor}\n"
    return f"""interface={device}
driver=nl80211
ssid2={ssid.hex()}
ignore_broadcast_ssid=1
hw_mode=b
channel=1
beacon_int={interval}
dtim_period=2
supported_rates=10 20
basic_rates=10 20
auth_algs=1
wpa=0
macaddr_acl=1
accept_mac_file={acl}
max_num_sta=1
{control_config}"""

def run(*args):
    subprocess.run(args, check=True)

def stop_hostapd(host):
    if host.poll() is None:
        host.terminate()
        try:
            host.wait(timeout=4)
        except subprocess.TimeoutExpired:
            host.kill()
            host.wait()


def start_host_ap(hostapd, config, ip, device, associated, host_mac, client_mac):
    line_buffer = shutil.which("stdbuf") or "/usr/bin/stdbuf"
    for attempt in range(3):
        run(ip, "link", "set", device, "down")
        run(IW, "dev", device, "set", "type", "managed")
        run(ip, "link", "set", device, "address", host_mac)
        # Leave time for pending scan/channel work to clear after taking the radio down.
        time.sleep((0.4, 1.0, 2.0)[attempt])
        associated.clear()
        enabled = threading.Event()
        busy = threading.Event()
        host = subprocess.Popen([line_buffer, "-oL", "-eL", hostapd, "-dd", str(config)],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")

        def follow_hostapd():
            for line in host.stdout:
                lower = line.lower()
                if "AP-ENABLED" in line:
                    enabled.set()
                if "failed to set channel" in lower and ("-16" in lower or "resource busy" in lower):
                    busy.set()
                if client_mac in lower:
                    if "associated (aid 1)" in lower:
                        associated.set()
                        print("Real DSi associated with AID 1.", flush=True)
                    elif "deauthenticat" in lower:
                        associated.clear()
                    if any(word in lower for word in ("authentication", "association", "associated")):
                        print(line.rstrip(), flush=True)
                elif ("AP-ENABLED" in line or "failed" in lower or "does not match" in lower
                      or "unknown ssid" in lower or "re-read configuration" in lower):
                    print(line.rstrip(), flush=True)

        watcher = threading.Thread(target=follow_hostapd, daemon=True)
        watcher.start()
        started = False
        try:
            until = time.monotonic() + 8
            while time.monotonic() < until and host.poll() is None and not busy.is_set():
                if enabled.wait(timeout=0.15):
                    state = subprocess.check_output([IW, "dev", device, "info"], text=True)
                    if re.search(r"^\s*type AP$", state, re.MULTILINE) and "channel 1 (2412 MHz)" in state:
                        started = True
                        return host
                    time.sleep(0.15)
        finally:
            if not started:
                stop_hostapd(host)
                watcher.join(timeout=1)
        if not busy.is_set() or attempt == 2:
            raise RuntimeError(f"hostapd did not start {device} as an AP on channel 1 (attempt {attempt + 1}).")
        print(f"Channel 1 is temporarily busy on {device}; retrying hostapd ({attempt + 2}/3).", flush=True)


def mac_address(value):
    if not re.fullmatch(r"[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}", value):
        raise argparse.ArgumentTypeError("Expected a MAC address such as 00:11:22:33:44:55")
    address = bytes.fromhex(value.replace(":", ""))
    if address == bytes(6) or address[0] & 1:
        raise argparse.ArgumentTypeError("Expected a nonzero unicast MAC address")
    return value.lower()


def wifi_adapters():
    for net in Path("/sys/class/net").iterdir():
        if not (net / "phy80211").exists():
            continue
        phy = (net / "phy80211").resolve().name
        driver = (net / "device/driver").resolve().name
        info = subprocess.check_output([IW, "dev", net.name, "info"], text=True)
        capabilities = subprocess.check_output([IW, "phy", phy, "info"], text=True)
        # Check advertised modes. Concurrent AP and monitor operation and
        # injected-frame timing must still be verified on the actual device.
        modes = re.search(r"Supported interface modes:\s*\n((?:\s*\*[^\n]+\n)+)", capabilities)
        supported = set(re.findall(r"\*\s+([^\n]+)", modes[1])) if modes else set()
        managed = any(line.strip() == "type managed" for line in info.splitlines())
        idle = not subprocess.check_output([IP, "-o", "addr", "show", "dev", net.name], text=True).strip()
        yield net.name, phy, driver, managed and idle and {"AP", "monitor"} <= supported


def select_adapter(requested):
    adapters = list(wifi_adapters())
    candidates = [entry for entry in adapters if entry[3] and (not requested or entry[0] == requested)]
    if len(candidates) != 1:
        for name, phy, driver, ready in adapters:
            print(f"{name}: {driver} ({phy}), {'candidate' if ready else 'unavailable'}")
        raise SystemExit("Select an idle AP/monitor-capable Wi-Fi interface with --adapter.")
    return candidates[0]


def run_radio(device, phy, host_mac, client_mac, emulator_pid):
    hostapd = shutil.which("hostapd")
    if not hostapd:
        raise SystemExit("Install hostapd first.")
    net = Path("/sys/class/net") / device
    previous_mac = (net / "address").read_text().strip()
    host_bytes = bytes.fromhex(host_mac.replace(":", ""))
    client_bytes = bytes.fromhex(client_mac.replace(":", ""))

    def is_reply(packet):
        if len(packet) < 8 or packet[0] != 0:
            return False
        offset = int.from_bytes(packet[2:4], "little")
        frame = packet[offset:]
        return (offset >= 8 and len(frame) >= 24 and (frame[0] & 0x0c) == 0x08
                and frame[4:22] == host_bytes + client_bytes + REPLY)

    monitor = "dsapmon0"
    if (Path("/sys/class/net") / monitor).exists():
        raise SystemExit(f"{monitor} already exists.")
    live = LiveRadio(host_bytes, client_bytes, is_reply, emulator_pid)
    _, interval, vendor = live.wait_for_lobby()
    with tempfile.TemporaryDirectory(prefix="ds-link-ap-") as folder:
        acl = Path(folder) / "allowed"
        acl.write_text(client_mac + "\n")
        control = Path(folder) / "control" if is_minigames_lobby(vendor) else None
        config = Path(folder) / "hostapd.conf"
        config.write_text(config_text(acl, device, (interval, vendor), control))
        associated = threading.Event()
        managed_before = subprocess.check_output(
            [NMCLI, "-t", "-f", "GENERAL.STATE", "device", "show", device], text=True)
        was_managed = "(unmanaged)" not in managed_before
        run(NMCLI, "device", "set", device, "managed", "no")
        host = None
        created = False
        try:
            subprocess.run([IW, "dev", device, "scan", "abort"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
            host = start_host_ap(hostapd, config, IP, device, associated, host_mac, client_mac)

            def change_lobby(new_interval, new_vendor):
                config.write_text(config_text(acl, device, (new_interval, new_vendor), control))
                result = subprocess.run(
                    ["hostapd_cli", "-p", str(control), "-i", device, "reload_config"],
                    capture_output=True, text=True, timeout=3)
                if result.returncode or result.stdout.strip().splitlines()[-1:] != ["OK"]:
                    raise RuntimeError(f"Could not switch minigames lobby: {result.stdout} {result.stderr}")

            run(IW, "phy", phy, "interface", "add", monitor, "type", "monitor")
            created = True
            run(IP, "link", "set", monitor, "up")
            with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as radio:
                radio.bind((monitor, 3))
                live.relay(radio, host, associated, RADIOTAP, vendor,
                           change_lobby if control else None)
        finally:
            if created:
                subprocess.run([IW, "dev", monitor, "del"], check=False)
            if host:
                stop_hostapd(host)
            commands = ([IP, "link", "set", device, "down"],
                        [IW, "dev", device, "set", "type", "managed"],
                        [IP, "link", "set", device, "address", previous_mac],
                        [NMCLI, "device", "set", device, "managed", "yes" if was_managed else "no"])
            results = [subprocess.run(command, check=False).returncode for command in commands]
            print("Adapter restored." if not any(results) else "Adapter restoration encountered an error.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List Wi-Fi interfaces without changing them")
    parser.add_argument("--adapter", help="Idle Linux Wi-Fi interface")
    parser.add_argument("--client-mac", type=mac_address, help="MAC address of the joining console")
    parser.add_argument("--host-mac", type=mac_address, default="00:09:bf:11:22:33",
                        help="Match the firmware MAC in melonDS settings")
    parser.add_argument("--emulator-pid", type=int)
    args = parser.parse_args()
    if args.list:
        for name, phy, driver, ready in wifi_adapters():
            print(f"{name}: {driver} ({phy}), {'candidate' if ready else 'unavailable'}")
        return
    if not args.client_mac:
        parser.error("--client-mac is required")
    if os.geteuid() != 0:
        parser.error("Run the radio relay with sudo")
    device, phy, driver, _ = select_adapter(args.adapter)
    print(f"Using {device} with {driver}. Create the lobby in melonDS.", flush=True)
    run_radio(device, phy, args.host_mac, args.client_mac, args.emulator_pid)


if __name__ == "__main__":
    main()
