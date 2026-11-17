#!/usr/bin/env python3
"""aiwit_mitm.py - capture and MITM the traffic of an AIWIT/EKEN BT60 Plus camera.

Two interception modes are supported:

  direct  The camera's `eonet` interface is reachable directly (the factory
          rootfs has 192.168.201.142/24, gateway 192.168.201.1). The host
          takes 192.168.201.1/24 on the attached interface.

  arp     The camera talks through its XR806 Wi-Fi bridge (normally
          10.28.255.240/24 behind the XR806). The host ARP-spoofs the XR806
          and the LAN gateway, forwards the traffic and redirects TCP
          80/443/58720 to local mitmproxy instances.

Only HTTP/HTTPS is decrypted. All traffic (including the raw TCP/UDP P2P,
STUN and command channels) is stored in capture.pcap for Wireshark/tshark.

Run with root on the analysis host. Use `camera-cmds` for the commands to
paste into the camera's UART root shell.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_WORKDIR = Path("/tmp/aiwit_mitm")
ADDON = Path(__file__).with_name("aiwit_addon.py")
CAMERA_DEFAULT_IP = "192.168.201.142"
CAMERA_INTERNAL_IP = "10.28.255.240"
CAMERA_MAC = "1c:6f:d1:82:0d:05"
ARP_PROTO = 0x0806


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def die(message: str) -> "NoReturn":
    print(f"[-] {message}", file=sys.stderr)
    raise SystemExit(1)


def info(message: str) -> None:
    print(f"[*] {message}")


def ok(message: str) -> None:
    print(f"[+] {message}")


def run(
    cmd: list[str],
    *,
    check: bool = True,
    capture: bool = True,
    timeout: int | None = None,
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        cmd,
        check=False,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        output = (result.stdout or "").strip()
        die(f"command failed ({result.returncode}): {' '.join(cmd)}\n{output}")
    return result


def have(command: str) -> bool:
    return shutil.which(command) is not None


def read_text(path: str) -> str | None:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def default_route() -> tuple[str, str]:
    out = run(["ip", "-4", "route", "show", "default"], capture=True).stdout
    match = re.search(r"default via (\S+) dev (\S+)", out)
    if not match:
        die("cannot find default IPv4 route")
    return match.group(1), match.group(2)


def iface_ipv4(iface: str) -> tuple[str, int] | None:
    out = run(["ip", "-4", "-o", "addr", "show", "dev", iface], check=False).stdout
    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out or "")
    if not match:
        return None
    return match.group(1), int(match.group(2))


def iface_mac(iface: str) -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        packed = fcntl.ioctl(
            sock.fileno(),
            0x8927,  # SIOCGIFHWADDR
            struct.pack("256s", iface[:15].encode()),
        )
    return ":".join(f"{byte:02x}" for byte in packed[18:24])


def neighbour(ip: str) -> str | None:
    out = run(["ip", "neigh", "show", ip], check=False).stdout or ""
    match = re.search(r"lladdr ([0-9a-fA-F:]{17})", out)
    return match.group(1).lower() if match else None


def subnet_for(iface: str) -> str | None:
    addr = iface_ipv4(iface)
    if not addr:
        return None
    ip, prefix = addr
    octets = ip.split(".")
    if prefix == 24:
        return ".".join(octets[:3]) + ".0/24"
    return None


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    # Prefer `ss`: connecting to a transparent mitmproxy port produces a
    # spurious "Transparent mode failure" log line for the health check.
    if have("ss"):
        out = run(["ss", "-H", "-ltn"], check=False).stdout or ""
        return bool(re.search(rf":{port}\s", out))
    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def wait_port(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if port_open(port):
            return True
        time.sleep(0.15)
    return False


def ipt(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    return run(["iptables", "-w", "5", *args], check=check)


def ipt_spec_delete(spec: list[str]) -> list[str]:
    """Turn an `-A` rule spec into the exact matching `-D` spec."""
    result = list(spec)
    for index, item in enumerate(result):
        if item in ("-A", "--append"):
            result[index] = "-D"
            break
    return result


def sysctl_get(key: str) -> str | None:
    return read_text("/proc/sys/" + key.replace(".", "/"))


def sysctl_set(key: str, value: str) -> None:
    run(["sysctl", "-w", f"{key}={value}"])


# ---------------------------------------------------------------------------
# ARP spoofing (no scapy needed)
# ---------------------------------------------------------------------------


class ArpSpoofer(threading.Thread):
    def __init__(
        self,
        iface: str,
        target_ip: str,
        target_mac: str,
        gateway_ip: str,
        gateway_mac: str,
        interval: float = 2.0,
    ) -> None:
        super().__init__(daemon=True)
        self.iface = iface
        self.target_ip = target_ip
        self.target_mac = target_mac
        self.gateway_ip = gateway_ip
        self.gateway_mac = gateway_mac
        self.host_mac = iface_mac(iface)
        self.interval = interval
        self.stop_event = threading.Event()
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ARP_PROTO))
        self.sock.bind((iface, 0))
        self.sock.settimeout(1.0)

    @staticmethod
    def _mac_bytes(mac: str) -> bytes:
        return bytes(int(part, 16) for part in mac.split(":"))

    @staticmethod
    def _ip_bytes(ip: str) -> bytes:
        return socket.inet_aton(ip)

    def _send(
        self,
        eth_dst: str,
        sender_ip: str,
        sender_mac: str,
        target_ip: str,
        target_mac: str,
        operation: int = 2,
    ) -> None:
        ethernet = (
            self._mac_bytes(eth_dst)
            + self._mac_bytes(self.host_mac)
            + struct.pack("!H", ARP_PROTO)
        )
        arp = struct.pack(
            "!HHBBH6s4s6s4s",
            1,  # Ethernet
            0x0800,  # IPv4
            6,  # hardware length
            4,  # protocol length
            operation,  # 1 = request, 2 = reply
            self._mac_bytes(sender_mac),
            self._ip_bytes(sender_ip),
            self._mac_bytes(target_mac),
            self._ip_bytes(target_ip),
        )
        self.sock.send(ethernet + arp)

    def _poison(self) -> None:
        # Tell the target that the gateway is at our MAC.
        self._send(
            self.target_mac,
            self.gateway_ip,
            self.host_mac,
            self.target_ip,
            self.target_mac,
        )
        # Tell the gateway that the target is at our MAC.
        self._send(
            self.gateway_mac,
            self.target_ip,
            self.host_mac,
            self.gateway_ip,
            self.gateway_mac,
        )

    def _restore(self) -> None:
        try:
            self._send(
                self.target_mac,
                self.gateway_ip,
                self.gateway_mac,
                self.target_ip,
                self.target_mac,
            )
            self._send(
                self.gateway_mac,
                self.target_ip,
                self.target_mac,
                self.gateway_ip,
                self.gateway_mac,
            )
        except OSError:
            pass

    def run(self) -> None:
        # A few quick packets first, then keep the cache poisoned.
        for _ in range(3):
            if self.stop_event.is_set():
                return
            self._poison()
            time.sleep(0.2)
        while not self.stop_event.wait(self.interval):
            try:
                self._poison()
            except OSError:
                break

    def stop(self) -> None:
        self.stop_event.set()
        self._restore()
        try:
            self.sock.close()
        except OSError:
            pass


def arp_resolve(iface: str, ip: str, timeout: float = 4.0) -> str | None:
    mac = neighbour(ip)
    if mac:
        return mac

    # Force the kernel to populate its neighbour entry. Even if the target
    # does not answer ICMP, the ARP exchange still updates `ip neigh`.
    run(["ping", "-c", "1", "-W", "1", ip], check=False, timeout=3)
    for _ in range(10):
        mac = neighbour(ip)
        if mac:
            return mac
        time.sleep(0.1)

    # Some devices answer nmap's ARP probe but not ours; nmap prints the MAC.
    if have("nmap"):
        out = run(["nmap", "-sn", "-PR", ip], check=False, timeout=20).stdout or ""
        match = re.search(r"MAC Address: ([0-9a-fA-F:]{17})", out)
        if match:
            return match.group(1).lower()

    host_mac = iface_mac(iface)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ARP_PROTO))
    sock.bind((iface, 0))
    sock.settimeout(0.5)
    request = (
        b"\xff" * 6
        + bytes(int(part, 16) for part in host_mac.split(":"))
        + struct.pack("!H", ARP_PROTO)
        + struct.pack(
            "!HHBBH6s4s6s4s",
            1,
            0x0800,
            6,
            4,
            1,
            bytes(int(part, 16) for part in host_mac.split(":")),
            socket.inet_aton(ip),
            b"\x00" * 6,
            b"\x00" * 4,
        )
    )
    deadline = time.time() + timeout
    try:
        while time.time() < deadline:
            sock.send(request)
            try:
                frame = sock.recv(65535)
            except socket.timeout:
                continue
            if len(frame) < 42:
                continue
            if frame[12:14] != struct.pack("!H", ARP_PROTO):
                continue
            operation = struct.unpack("!H", frame[20:22])[0]
            if operation != 2:
                continue
            sender_ip = socket.inet_ntoa(frame[28:32])
            if sender_ip == ip:
                sender_mac = ":".join(f"{b:02x}" for b in frame[22:28])
                return sender_mac
    finally:
        sock.close()
    return None


# ---------------------------------------------------------------------------
# capture setup
# ---------------------------------------------------------------------------


def start_mitm(
    workdir: Path,
    https_port: int,
    http_port: int,
    log_path: Path,
) -> dict[str, subprocess.Popen]:
    confdir = workdir / "mitmproxy"
    confdir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["AIWIT_LOG"] = str(log_path)
    # Wireshark can decrypt the TLS sessions from this NSS key log.
    keylog_path = workdir / "sslkeys.log"
    keylog_path.write_bytes(b"")
    env["SSLKEYLOGFILE"] = str(keylog_path)
    processes: dict[str, subprocess.Popen] = {}

    def launch(name: str, port: int, stream: Path) -> None:
        if port_open(port):
            die(
                f"port {port} is already in use; run 'aiwit_mitm.py stop' "
                f"or kill the stale mitmdump first"
            )
        out = open(stream, "wb", buffering=0)
        cmd = [
            "mitmdump",
            "--mode",
            "transparent",
            "--listen-host",
            "0.0.0.0",
            "--listen-port",
            str(port),
            "--set",
            f"confdir={confdir}",
            # The camera resolves API/OSS/push hosts to IPs and does not send
            # SNI, so upstream certs can legitimately not match the IP.
            # The camera itself uses MBEDTLS_SSL_VERIFY_NONE; don't let the
            # proxy reject the upstream connection either.
            "--ssl-insecure",
            "--set",
            "connection_strategy=lazy",
            "-w",
            str(workdir / f"flows_{name}.mitm"),
            "-s",
            str(ADDON),
        ]
        info(f"starting mitmdump ({name}) on 0.0.0.0:{port}")
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        processes[name] = proc
        if not wait_port(port):
            tail = ""
            try:
                tail = (workdir / f"mitm_{name}.log").read_text()[-2000:]
            except OSError:
                pass
            die(f"mitmdump ({name}) did not open port {port}\n{tail}")

    try:
        launch("https", https_port, workdir / "mitm_https.log")
        launch("http", http_port, workdir / "mitm_http.log")
    except BaseException:
        for proc in processes.values():
            proc.terminate()
        raise
    return processes


def start_tcpdump(iface: str, expression: str, workdir: Path) -> subprocess.Popen | None:
    if not have("tcpdump"):
        info("tcpdump not found; raw capture disabled")
        return None
    out = open(workdir / "tcpdump.log", "wb", buffering=0)
    cmd = ["tcpdump", "-i", iface, "-s", "0", "-U", "-w", str(workdir / "capture.pcap"), expression]
    info(f"starting tcpdump: {' '.join(cmd)}")
    return subprocess.Popen(
        cmd,
        stdout=out,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )


def install_rules(
    *,
    iface: str,
    src_ip: str,
    uplink: str,
    https_port: int,
    http_port: int,
    tag: str,
) -> list[list[str]]:
    rules: list[list[str]] = []

    def add(spec: list[str]) -> None:
        ipt(spec)
        rules.append(spec)

    # Redirect HTTP/HTTPS from the camera/XR806 to local mitmproxy.
    for dport, to_port in (("443", https_port), ("80", http_port), ("58720", http_port)):
        spec = [
            "-t",
            "nat",
            "-A",
            "PREROUTING",
            "-i",
            iface,
            "-s",
            src_ip,
            "-p",
            "tcp",
            "--dport",
            dport,
            "-m",
            "comment",
            "--comment",
            tag,
            "-j",
            "REDIRECT",
            "--to-ports",
            str(to_port),
        ]
        add(spec)

    # Forwarding + NAT so everything that is not redirected still works.
    for spec in (
        ["-A", "FORWARD", "-s", src_ip, "-m", "comment", "--comment", tag, "-j", "ACCEPT"],
        ["-A", "FORWARD", "-d", src_ip, "-m", "comment", "--comment", tag, "-j", "ACCEPT"],
        ["-t", "nat", "-A", "POSTROUTING", "-s", src_ip, "-o", uplink, "-m", "comment", "--comment", tag, "-j", "MASQUERADE"],
    ):
        add(spec)

    return rules


def remove_rules(rules: list[list[str]]) -> None:
    for spec in reversed(rules):
        delete = ipt_spec_delete(spec)
        result = ipt(delete, check=False)
        if result.returncode != 0:
            # Rule may have already disappeared; do not mask real failures.
            info(f"could not delete rule: {' '.join(delete)}")


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def cmd_camera_cmds(args: argparse.Namespace) -> int:
    direct_ip = args.camera_ip or CAMERA_DEFAULT_IP
    host_ip = args.host_ip or "192.168.201.1"
    if args.mode == "arp":
        print(
            f"""\
# --- tryb ARP (kamera za mostkiem XR806) ---
# Kamera normalnie ma 10.28.255.240/24 za XR806; nie trzeba zmieniać jej IP.
# Sprawdź na kamerze:
ifconfig eonet
route -n

# XR806 ma na Twojej sieci Wi-Fi adres, który podajesz jako --target-ip.
# Po uruchomieniu skryptu na hoście ruch XR806 jest przekierowany.

# --- certyfikat ---
# Ten firmware NIE ma magazynu CA i NIE weryfikuje certyfikatu serwera.
# Nie ma więc polecenia, które doda certyfikat do zaufanych.
# Kontrola:
ls -ld /etc/ssl /etc/ssl/certs 2>/dev/null || echo "brak /etc/ssl/certs"
"""
        )
        return 0

    print(
        f"""\
# --- tryb DIRECT (kamera podłączona bezpośrednio, eonet) ---
# Na kamerze (UART, root):
ifconfig eonet {direct_ip} netmask 255.255.255.0 up
route add default gw {host_ip}
# Host nie jest serwerem DNS; użyj publicznego DNS albo DNS routera:
echo 'nameserver 1.1.1.1' > /etc/resolv.conf

# Test:
ping -c 2 {host_ip}

# Jeśli ciapp nadpisze konfigurację sieci, zatrzymaj go na chwilę:
# kill -STOP $(pidof ciapp)
# ... wykonaj powyższe ...
# kill -CONT $(pidof ciapp)

# --- certyfikat ---
# Ten firmware NIE ma magazynu CA i NIE weryfikuje certyfikatu serwera.
# Nie ma więc polecenia, które doda certyfikat do zaufanych.
# Kontrola:
ls -ld /etc/ssl /etc/ssl/certs 2>/dev/null || echo "brak /etc/ssl/certs"
"""
    )
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    iface = args.iface
    if not iface:
        _, iface = default_route()
    subnet = args.subnet or subnet_for(iface)
    if not subnet:
        die(f"cannot determine IPv4 subnet for {iface}; pass --subnet")
    info(f"scanning {subnet} on {iface}")
    if have("nmap"):
        result = run(["nmap", "-sn", "-PR", subnet], check=False, timeout=120)
        print(result.stdout or "")
    else:
        info("nmap not found; using neighbour table")
    out = run(["ip", "neigh", "show"], check=False).stdout or ""
    print(out)
    wanted = (args.mac or CAMERA_MAC).lower()
    for line in out.splitlines():
        if wanted in line.lower():
            ok(f"camera/XR806 candidate: {line.strip()}")
    return 0


def cmd_start(args: argparse.Namespace) -> int:
    if not args.dry_run and os.geteuid() != 0:
        die("start/stop need root (iptables, raw ARP). Re-run with sudo.")
    if not have("mitmdump"):
        die("mitmdump not found; install mitmproxy")

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    state_path = workdir / "state.json"
    if state_path.exists():
        die(f"state already exists: {state_path} (run stop first)")

    gateway_ip, uplink_iface = default_route()
    if args.gateway_ip:
        gateway_ip = args.gateway_ip
    iface = args.iface or uplink_iface
    if args.uplink:
        uplink_iface = args.uplink

    mode = args.mode
    camera_ip = args.camera_ip or (CAMERA_INTERNAL_IP if mode == "arp" else CAMERA_DEFAULT_IP)
    host_ip = args.host_ip
    target_ip = args.target_ip

    if mode == "direct":
        if not args.iface:
            die("direct mode needs --iface (the NIC connected to the camera's eonet)")
        host_ip = host_ip or "192.168.201.1"
        src_ip = camera_ip
        if not args.dry_run:
            run(["ip", "link", "set", iface, "up"])
    else:
        host_ip = host_ip or (iface_ipv4(iface)[0] if iface_ipv4(iface) else None)
        if not host_ip:
            die(f"interface {iface} has no IPv4 address; pass --host-ip")
        if not target_ip:
            die("ARP mode needs --target-ip (the XR806's IP on your LAN)")
        src_ip = target_ip

    tag = f"aiwit-mitm-{int(time.time())}"
    info(f"mode={mode} iface={iface} uplink={uplink_iface} host_ip={host_ip} src_ip={src_ip}")

    added_ip = False
    if mode == "direct" and not args.dry_run:
        existing = iface_ipv4(iface)
        if not existing or existing[0] != host_ip:
            info(f"adding {host_ip}/24 to {iface}")
            run(["ip", "addr", "add", f"{host_ip}/24", "dev", iface])
            added_ip = True

    if args.dry_run:
        ok("dry-run: no proxies, iptables or tcpdump started")
        print(f"would start mitmdump on {args.https_port} (https) and {args.http_port} (http)")
        print(f"would capture with tcpdump on {iface}: host {src_ip}")
        print(f"would add state: {state_path}")
        return 0

    # Start proxies first; if one fails, do not leave firewall state behind.
    processes: dict[str, subprocess.Popen] = {}
    tcpdump_proc: subprocess.Popen | None = None
    arp_proc: subprocess.Popen | None = None
    arp_info: dict | None = None
    rules: list[list[str]] = []
    old_sysctls: dict[str, str | None] = {}
    try:
        processes = start_mitm(workdir, args.https_port, args.http_port, workdir / "flows.jsonl")
        if not args.no_tcpdump:
            tcpdump_proc = start_tcpdump(iface, f"host {src_ip}", workdir)

        # sysctls
        for key in ("net.ipv4.ip_forward",):
            old_sysctls[key] = sysctl_get(key)
            sysctl_set(key, "1")
        if mode == "arp":
            for key in ("net.ipv4.conf.all.rp_filter", f"net.ipv4.conf.{iface}.rp_filter"):
                old_sysctls[key] = sysctl_get(key)
                sysctl_set(key, "2")

        rules = install_rules(
            iface=iface,
            src_ip=src_ip,
            uplink=uplink_iface,
            https_port=args.https_port,
            http_port=args.http_port,
            tag=tag,
        )

        if mode == "arp":
            target_mac = args.target_mac or arp_resolve(iface, target_ip)
            if not target_mac:
                die(f"cannot resolve MAC for target {target_ip}")
            gateway_mac = args.gateway_mac or arp_resolve(iface, gateway_ip)
            if not gateway_mac:
                die(f"cannot resolve MAC for gateway {gateway_ip}")
            info(f"ARP: {target_ip} ({target_mac}) <-> {gateway_ip} ({gateway_mac}) via {iface_mac(iface)}")
            arp_log = open(workdir / "arp.log", "wb", buffering=0)
            arp_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(Path(__file__).resolve()),
                    "--workdir",
                    str(workdir),
                    "arp-worker",
                    "--iface",
                    iface,
                    "--target-ip",
                    target_ip,
                    "--target-mac",
                    target_mac,
                    "--gateway-ip",
                    gateway_ip,
                    "--gateway-mac",
                    gateway_mac,
                ],
                stdout=arp_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            arp_info = {
                "target_ip": target_ip,
                "target_mac": target_mac,
                "gateway_ip": gateway_ip,
                "gateway_mac": gateway_mac,
            }

        state = {
            "mode": mode,
            "iface": iface,
            "uplink": uplink_iface,
            "camera_ip": camera_ip,
            "host_ip": host_ip,
            "src_ip": src_ip,
            "target_ip": target_ip,
            "target_mac": args.target_mac,
            "gateway_ip": gateway_ip,
            "gateway_mac": args.gateway_mac,
            "https_port": args.https_port,
            "http_port": args.http_port,
            "tag": tag,
            "pids": {name: proc.pid for name, proc in processes.items()},
            "tcpdump_pid": tcpdump_proc.pid if tcpdump_proc else None,
            "arp_pid": arp_proc.pid if arp_proc else None,
            "arp": arp_info,
            "rules": rules,
            "old_sysctls": old_sysctls,
            "added_ip": added_ip,
        }
        write_json(state_path, state)
    except BaseException:
        info("cleaning up after failed start")
        if arp_proc:
            arp_proc.terminate()
            try:
                arp_proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                arp_proc.kill()
        if tcpdump_proc:
            tcpdump_proc.terminate()
        for proc in processes.values():
            proc.terminate()
        remove_rules(rules)
        for key, old in old_sysctls.items():
            if old is not None:
                sysctl_set(key, old)
        if added_ip:
            run(["ip", "addr", "del", f"{host_ip}/24", "dev", iface], check=False)
        raise

    ok(f"capture running; logs in {workdir}")
    print(f"    flows JSONL : {workdir / 'flows.jsonl'}")
    print(f"    flows mitm  : {workdir / 'flows_https.mitm'} / flows_http.mitm")
    print(f"    raw pcap    : {workdir / 'capture.pcap'}")
    print(f"    mitm CA     : {workdir / 'mitmproxy' / 'mitmproxy-ca-cert.pem'}")
    print()
    print("Camera-side commands:")
    cmd_camera_cmds(
        argparse.Namespace(
            mode=mode,
            camera_ip=camera_ip,
            host_ip=host_ip,
        )
    )
    print("When finished: sudo ./aiwit_mitm.py stop")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    if os.geteuid() != 0:
        die("stop needs root (iptables, raw ARP). Re-run with sudo.")
    workdir = Path(args.workdir)
    state_path = workdir / "state.json"
    if not state_path.exists():
        info(f"no state file at {state_path}")
        return 0
    state = read_json(state_path)

    # Stop the ARP worker first; it restores the correct mappings on SIGTERM.
    arp_pid = state.get("arp_pid")
    if arp_pid:
        try:
            os.kill(arp_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        time.sleep(0.5)

    arp_state = state.get("arp")
    if arp_state:
        # Best effort extra restore in case the worker already died.
        try:
            iface = state["iface"]
            spoofer = ArpSpoofer(
                iface,
                arp_state["target_ip"],
                arp_state["target_mac"],
                arp_state["gateway_ip"],
                arp_state["gateway_mac"],
            )
            spoofer._restore()
            spoofer.sock.close()
        except OSError as exc:
            info(f"ARP restore skipped: {exc}")

    for pid in state.get("pids", {}).values():
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if state.get("tcpdump_pid"):
        try:
            os.kill(state["tcpdump_pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass

    remove_rules(state.get("rules", []))
    for key, old in state.get("old_sysctls", {}).items():
        if old is not None:
            sysctl_set(key, old)
    if state.get("added_ip"):
        run(
            [
                "ip",
                "addr",
                "del",
                f"{state['host_ip']}/24",
                "dev",
                state["iface"],
            ],
            check=False,
        )

    state_path.unlink(missing_ok=True)
    ok("stopped and firewall/sysctl state restored")
    return 0


def cmd_arp_worker(args: argparse.Namespace) -> int:
    """Long-lived ARP poisoner; started as a separate process by `start`."""
    spoofer = ArpSpoofer(
        args.iface,
        args.target_ip,
        args.target_mac,
        args.gateway_ip,
        args.gateway_mac,
    )
    stopping = threading.Event()

    def handle_signal(_signum, _frame) -> None:
        if stopping.is_set():
            return
        stopping.set()
        spoofer.stop()
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    spoofer.start()
    info(
        f"ARP worker poisoning {args.target_ip} <-> {args.gateway_ip} on {args.iface}"
    )
    while not stopping.wait(1.0):
        pass
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    workdir = Path(args.workdir)
    state_path = workdir / "state.json"
    if not state_path.exists():
        info("no active capture")
        return 0
    state = read_json(state_path)
    print(json.dumps(state, indent=2))
    for name, pid in state.get("pids", {}).items():
        try:
            os.kill(pid, 0)
            ok(f"mitmdump/{name} running (pid {pid})")
        except ProcessLookupError:
            info(f"mitmdump/{name} not running (pid {pid})")
    log = workdir / "flows.jsonl"
    if log.exists():
        print(f"\nlast events from {log}:")
        lines = log.read_text(errors="replace").splitlines()[-5:]
        for line in lines:
            print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Capture/MITM AIWIT/EKEN BT60 Plus camera traffic",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--workdir", default=str(DEFAULT_WORKDIR), help="state/log directory")
    sub = parser.add_subparsers(dest="command", required=True)

    start = sub.add_parser("start", help="start proxies, capture and redirection")
    start.add_argument("--mode", choices=("direct", "arp"), default="arp")
    start.add_argument("--iface", help="interface towards camera / Wi-Fi")
    start.add_argument("--uplink", help="interface with internet access (default route)")
    start.add_argument("--camera-ip", help="camera eonet IP (direct mode) or filter hint")
    start.add_argument("--target-ip", help="XR806 LAN IP in ARP mode")
    start.add_argument("--target-mac", help="XR806 MAC (auto-resolved)")
    start.add_argument("--gateway-ip", help="LAN gateway IP (auto)")
    start.add_argument("--gateway-mac", help="LAN gateway MAC (auto)")
    start.add_argument("--host-ip", help="host IP on the camera link")
    start.add_argument("--https-port", type=int, default=8443)
    start.add_argument("--http-port", type=int, default=8080)
    start.add_argument("--no-tcpdump", action="store_true")
    start.add_argument("--dry-run", action="store_true")
    start.set_defaults(func=cmd_start)

    stop = sub.add_parser("stop", help="stop everything and restore state")
    stop.set_defaults(func=cmd_stop)

    status = sub.add_parser("status", help="show active state and recent flows")
    status.set_defaults(func=cmd_status)

    camera = sub.add_parser("camera-cmds", help="print commands for the camera UART shell")
    camera.add_argument("--mode", choices=("direct", "arp"), default="direct")
    camera.add_argument("--camera-ip", default=CAMERA_DEFAULT_IP)
    camera.add_argument("--host-ip", default="192.168.201.1")
    camera.set_defaults(func=cmd_camera_cmds)

    discover = sub.add_parser("discover", help="scan for the XR806/camera on the LAN")
    discover.add_argument("--iface")
    discover.add_argument("--subnet")
    discover.add_argument("--mac", default=CAMERA_MAC)
    discover.set_defaults(func=cmd_discover)

    arp_worker = sub.add_parser("arp-worker", help="internal ARP worker (do not call)")
    arp_worker.add_argument("--iface", required=True)
    arp_worker.add_argument("--target-ip", required=True)
    arp_worker.add_argument("--target-mac", required=True)
    arp_worker.add_argument("--gateway-ip", required=True)
    arp_worker.add_argument("--gateway-mac", required=True)
    arp_worker.set_defaults(func=cmd_arp_worker)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
