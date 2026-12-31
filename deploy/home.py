#!/usr/bin/env python3
"""Manage a home-LAN-only HTTPS entry without router, firewall or trust changes."""
from __future__ import annotations

import argparse
import http.client
import json
import os
from pathlib import Path
import plistlib
import shutil
import socket
import ssl
import subprocess
import sys
import time

import office

ROOT = office.ROOT
HOME_TLS = ROOT / "deploy/.home-tls"
HOME_ENV = ROOT / "deploy/.env.home"
NETWORK = ROOT / "deploy/.home-network.json"
SOURCE_GATE = ROOT / "deploy/lan_gate.py"
RUNTIME = Path.home() / "Library/Application Support/Demo Procurement/Home Gateway"
LABEL = "example.procure.procurement.home-gateway"
PLIST = Path.home() / f"Library/LaunchAgents/{LABEL}.plist"
PYTHON = (ROOT / "backend/.venv/bin/python").resolve()


def compose(*args: str) -> list[str]:
    return ["docker", "compose", "--env-file", str(office.PRIVATE_ENV),
            "--env-file", str(HOME_ENV), "-f", "compose.yaml", "-f", "compose.home.yaml", *args]


def read_config() -> dict:
    # The gate validates the complete structure, network identity, fixed ports,
    # RFC1918 CIDR and MAC before any networking or Compose changes take place.
    office.run([str(PYTHON), str(SOURCE_GATE), "--config", str(NETWORK), "--check"])
    return json.loads(NETWORK.read_text())


def prepare(args) -> None:
    config = {"interface": args.interface, "listen_ip": args.ip, "listen_port": 8443,
              "allowed_cidr": args.cidr, "gateway_ip": args.gateway, "gateway_mac": args.gateway_mac}
    if NETWORK.exists():
        if json.loads(NETWORK.read_text()) != config:
            raise RuntimeError("Home network changed; explicit configuration/certificate review is required.")
    else:
        office.private_write(NETWORK, json.dumps(config, indent=2) + "\n")
    read_config()
    office.prepare(args.ip, args.hostname, tls_dir=HOME_TLS, env_path=HOME_ENV, prefix="PROCUREMENT_HOME")
    outputs = ROOT / "outputs"
    outputs.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Only the PUBLIC certificate is exported for manual device trust setup.
    shutil.copyfile(HOME_TLS / "authority/office-ca.crt", outputs / "home-network-ca.crt")
    os.chmod(outputs / "home-network-ca.crt", 0o600)
    print("Preparation only. No router, firewall, certificate trust or listener changes.")


def check_tls_backend(config: dict, *, via_gate: bool = False) -> dict:
    """Verify end-to-end TLS and LAN auth boundary before publishing the gate."""
    address = config["listen_ip"]
    context = ssl.create_default_context(cafile=str(HOME_TLS / "authority/office-ca.crt"))
    target = (address, 8443) if via_gate else ("127.0.0.1", 9443)
    raw = socket.create_connection(target, timeout=3, source_address=(address, 0) if via_gate else None)
    try:
        if not via_gate:
            raw.sendall(f"PROXY TCP4 {address} {address} 45000 8443\r\n".encode("ascii"))
        with context.wrap_socket(raw, server_hostname=address) as secured:
            secured.sendall(f"GET /api/v1/auth/status HTTP/1.1\r\nHost: {address}:8443\r\nConnection: close\r\n\r\n".encode("ascii"))
            response = http.client.HTTPResponse(secured)
            response.begin()
            result = json.loads(response.read(8192))
            if response.status != 200 or result.get("enabled") is not True or result.get("local_setup_allowed") is not False:
                raise RuntimeError("Home TLS/account boundary verification failed; gateway not opened.")
            return result
    finally:
        raw.close()


def job_target() -> str:
    return f"gui/{os.getuid()}/{LABEL}"


def unload_gate() -> None:
    existing = subprocess.run(["/bin/launchctl", "print", job_target()], capture_output=True, text=True)
    if existing.returncode == 0:
        office.run(["/bin/launchctl", "bootout", job_target()])


def write_plist(*, run_at_load: bool) -> None:
    arguments = [str(PYTHON), "-u", str(RUNTIME / "lan_gate.py"), "--config", str(RUNTIME / "network.json")]
    if PLIST.exists():
        previous = plistlib.loads(PLIST.read_bytes())
        if previous.get("Label") != LABEL or previous.get("ProgramArguments") != arguments:
            raise RuntimeError("Existing LaunchAgent differs; refusing to replace an unrelated job.")
    contents = {"Label": LABEL, "ProgramArguments": arguments,
                "RunAtLoad": run_at_load, "KeepAlive": False, "ProcessType": "Background",
                "WorkingDirectory": str(RUNTIME), "Umask": 0o077,
                "StandardOutPath": str(RUNTIME / "gateway.log"),
                "StandardErrorPath": str(RUNTIME / "gateway-error.log")}
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps(contents))
    os.chmod(PLIST, 0o600)


def install_gate() -> None:
    RUNTIME.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(RUNTIME, 0o700)
    unload_gate()
    for source, target in ((SOURCE_GATE, RUNTIME / "lan_gate.py"), (NETWORK, RUNTIME / "network.json")):
        shutil.copyfile(source, target)
        os.chmod(target, 0o600)
    write_plist(run_at_load=True)
    office.run(["/bin/launchctl", "bootstrap", f"gui/{os.getuid()}", str(PLIST)])
    # KeepAlive=false: a changed/unknown network remains stopped until a deliberate restart.


def start(confirmed: bool) -> None:
    if not confirmed:
        raise RuntimeError("Use --home-network-confirmed only when intentionally on the configured home network.")
    config = read_config()
    env = office.office_config(HOME_ENV, "PROCUREMENT_HOME")
    if env["PROCUREMENT_HOME_IP"] != config["listen_ip"]:
        raise RuntimeError("Home Compose and gateway addresses differ.")
    office.prepare(config["listen_ip"], env["PROCUREMENT_HOME_HOSTNAME"], tls_dir=HOME_TLS,
                   env_path=HOME_ENV, prefix="PROCUREMENT_HOME")
    # The private proxy key alone is never enough; the image must support employee sessions.
    office.verify_account_image()
    office.backup()
    unload_gate()
    # Explicitly recopy TLS on each start, including reviewed certificate renewals.
    office.run(compose("run", "--rm", "--no-deps", "tls-init"))
    office.run(compose("up", "-d"))
    office.run(compose("restart", "web"))
    check_tls_backend(config)
    read_config()  # Recheck after Docker startup, before opening any LAN socket.
    install_gate()
    # launchctl bootstrap is not proof that its child bound the port successfully.
    for attempt in range(10):
        try:
            check_tls_backend(config, via_gate=True)
            break
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            if attempt == 9:
                stop()
                raise RuntimeError("Gateway did not pass verified TLS health checks; stopped. Local app/data retained.")
            time.sleep(0.5)
    print(f"Home gateway loaded: https://{config['listen_ip']}:8443")
    print("Only the configured home IPv4 subnet is allowed. Certificate trust and login are still required.")


def stop() -> None:
    unload_gate()
    if PLIST.exists():
        write_plist(run_at_load=False)
    print("Home gateway stopped (including next-login auto-start). Local Docker/data are retained.")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    preparation = commands.add_parser("prepare")
    for field in ("ip", "hostname", "interface", "cidr", "gateway", "gateway-mac"):
        preparation.add_argument("--" + field, required=True)
    begin = commands.add_parser("start")
    begin.add_argument("--home-network-confirmed", action="store_true")
    commands.add_parser("stop")
    commands.add_parser("status")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args)
        elif args.command == "start":
            start(args.home_network_confirmed)
        elif args.command == "stop":
            stop()
        else:
            read_config()
            print(office.run(compose("ps")))
            job = office.run(["/bin/launchctl", "print", job_target()])
            for line in job.splitlines():
                if line.strip().startswith(("state =", "pid =", "last exit code =")):
                    print(line.strip())
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
