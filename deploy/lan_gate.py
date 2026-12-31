#!/usr/bin/env python3
"""Fail-closed, IPv4-only TLS pass-through gate for this Mac's private LAN.

TLS stays between the browser and loopback-only Nginx. The sole upstream is
127.0.0.1:9443 and receives a PROXY v1 header before the unmodified TLS stream.
Changing Wi-Fi/network identity requires an explicit new configuration/start.
"""
from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
import ipaddress
import json
import logging
from pathlib import Path
import re
import signal
import socket
import subprocess
from typing import Callable


UPSTREAM = ("127.0.0.1", 9443)
LISTEN_PORT = 8443
MAX_CONNECTIONS = 64
IDLE_SECONDS = 120.0
CHECK_SECONDS = 2.0
CHUNK_BYTES = 64 * 1024
RFC1918 = tuple(ipaddress.IPv4Network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))
CONFIG_KEYS = frozenset({
    "interface", "listen_ip", "listen_port", "allowed_cidr", "gateway_ip", "gateway_mac",
})


class ConfigurationError(ValueError):
    pass


class NetworkError(RuntimeError):
    pass


def normalize_mac(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{1,2}(?::[0-9a-fA-F]{1,2}){5}", value):
        raise ConfigurationError("Invalid gateway MAC address")
    parts = [int(part, 16) for part in value.split(":")]
    if not any(parts) or parts[0] & 1:
        raise ConfigurationError("Gateway MAC must be a nonzero unicast address")
    return ":".join(f"{part:02x}" for part in parts)


@dataclass(frozen=True)
class Config:
    interface: str
    listen_ip: ipaddress.IPv4Address
    listen_port: int
    allowed_cidr: ipaddress.IPv4Network
    gateway_ip: ipaddress.IPv4Address
    gateway_mac: str

    @classmethod
    def parse(cls, raw: object) -> "Config":
        if not isinstance(raw, dict) or set(raw) != CONFIG_KEYS:
            raise ConfigurationError("Configuration must contain exactly the documented six fields")
        if raw["interface"] != "en0":
            raise ConfigurationError("Only the Mac's en0 interface is supported")
        if type(raw["listen_port"]) is not int or raw["listen_port"] != LISTEN_PORT:
            raise ConfigurationError("LAN listener port must be 8443")
        try:
            if any(not isinstance(raw[key], str) for key in ("listen_ip", "gateway_ip", "allowed_cidr")):
                raise ValueError("Address fields must be strings")
            address = ipaddress.IPv4Address(raw["listen_ip"])
            gateway = ipaddress.IPv4Address(raw["gateway_ip"])
            network = ipaddress.IPv4Network(raw["allowed_cidr"], strict=True)
        except ValueError as exc:
            raise ConfigurationError("Expected explicit IPv4 addresses and a canonical IPv4 CIDR") from exc
        if network.prefixlen < 24 or network.prefixlen > 30 or not any(network.subnet_of(block) for block in RFC1918):
            raise ConfigurationError("LAN must be an RFC1918 subnet between /24 and /30")
        excluded = {network.network_address, network.broadcast_address}
        if address not in network or gateway not in network or address in excluded or gateway in excluded or address == gateway:
            raise ConfigurationError("Listener and gateway must be distinct usable addresses inside the LAN")
        return cls("en0", address, LISTEN_PORT, network, gateway, normalize_mac(raw["gateway_mac"]))


def load_config(path: Path) -> Config:
    def unique_pairs(pairs: list[tuple[str, object]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ConfigurationError("Duplicate configuration field")
            result[key] = value
        return result

    try:
        with path.open("r", encoding="utf-8") as handle:
            data = handle.read(8193)
        if len(data) > 8192:
            raise ConfigurationError("Configuration is too large")
        return Config.parse(json.loads(data, object_pairs_hook=unique_pairs))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigurationError("Could not read a valid LAN configuration") from exc


@dataclass(frozen=True)
class NetworkIdentity:
    interface: str
    local_ip: ipaddress.IPv4Address
    network: ipaddress.IPv4Network
    gateway_ip: ipaddress.IPv4Address
    gateway_mac: str

    def matches(self, config: Config) -> bool:
        return self == NetworkIdentity(
            config.interface, config.listen_ip, config.allowed_cidr,
            config.gateway_ip, config.gateway_mac,
        )


def _command(argv: list[str]) -> str:
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise NetworkError("Network identity command failed") from exc
    if result.returncode != 0 or result.stderr.strip():
        raise NetworkError("Network identity command returned an error")
    return result.stdout


def parse_network(route: str, interface: str, arp: str, config: Config) -> NetworkIdentity:
    """Strictly parse only the required macOS fields; absent/ambiguous values deny access."""
    def route_field(name: str) -> str:
        values = re.findall(rf"^\s*{name}:\s*(\S+)\s*$", route, re.MULTILINE)
        if len(values) != 1:
            raise NetworkError("Missing or ambiguous default route")
        return values[0]

    try:
        device = route_field("interface")
        gateway = ipaddress.IPv4Address(route_field("gateway"))
        header = re.match(r"^en0: flags=[0-9a-fA-F]+<([^>]+)>", interface)
        if not header or not {"UP", "RUNNING"}.issubset(set(header[1].split(","))):
            raise NetworkError("Configured interface is not running")
        if re.findall(r"^\s*status:\s*(\S+)\s*$", interface, re.MULTILINE) != ["active"]:
            raise NetworkError("Configured interface is not active")
        ipv4 = re.findall(r"^\s*inet\s+(\S+)\s+netmask\s+(\S+)(?:\s+.*)?$", interface, re.MULTILINE)
        if len(ipv4) != 1:
            raise NetworkError("Missing or ambiguous interface IPv4 address")
        address = ipaddress.IPv4Address(ipv4[0][0])
        mask_raw = ipv4[0][1]
        mask = str(ipaddress.IPv4Address(int(mask_raw, 16))) if mask_raw.startswith("0x") else mask_raw
        network = ipaddress.IPv4Network(f"{address}/{mask}", strict=False)
        arp_match = re.fullmatch(
            r"[^\n]*\(([^)]+)\) at ([0-9a-fA-F:]+) on ([A-Za-z0-9]+)(?: [^\n]*)?", arp.strip(),
        )
        if not arp_match or ipaddress.IPv4Address(arp_match[1]) != gateway or arp_match[3] != device:
            raise NetworkError("Gateway ARP identity unavailable or inconsistent")
        return NetworkIdentity(device, address, network, gateway, normalize_mac(arp_match[2]))
    except (ValueError, IndexError) as exc:
        raise NetworkError("Unrecognized network identity") from exc


def read_network(config: Config) -> NetworkIdentity:
    # All arguments are fixed or validated IPv4 values. No shell is invoked.
    return parse_network(
        _command(["/sbin/route", "-n", "get", "default"]),
        _command(["/sbin/ifconfig", "en0"]),
        _command(["/usr/sbin/arp", "-n", str(config.gateway_ip)]),
        config,
    )


def peer_allowed(peer: object, config: Config) -> bool:
    if not isinstance(peer, tuple) or len(peer) != 2 or type(peer[1]) is not int or not 1 <= peer[1] <= 65535:
        return False
    try:
        address = ipaddress.IPv4Address(peer[0])
    except (ValueError, TypeError):
        return False
    return address in config.allowed_cidr and address not in {
        config.allowed_cidr.network_address, config.allowed_cidr.broadcast_address, config.gateway_ip,
    }


def proxy_header(peer: tuple[str, int], config: Config) -> bytes:
    if not peer_allowed(peer, config):
        raise ValueError("Source is not an allowed LAN peer")
    return f"PROXY TCP4 {ipaddress.IPv4Address(peer[0])} {config.listen_ip} {peer[1]} {config.listen_port}\r\n".encode("ascii")


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 2)
    except (OSError, asyncio.TimeoutError):
        pass


async def relay(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter,
                upstream_reader: asyncio.StreamReader, upstream_writer: asyncio.StreamWriter) -> None:
    """Bounded chunks/backpressure; idle is shared across both traffic directions."""
    loop = asyncio.get_running_loop()
    last_activity = loop.time()

    async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal last_activity
        while data := await reader.read(CHUNK_BYTES):
            writer.write(data)
            await writer.drain()
            last_activity = loop.time()

    async def idle_limit() -> None:
        while (remaining := IDLE_SECONDS - (loop.time() - last_activity)) > 0:
            await asyncio.sleep(remaining)

    tasks = {asyncio.create_task(pump(client_reader, upstream_writer)),
             asyncio.create_task(pump(upstream_reader, client_writer)),
             asyncio.create_task(idle_limit())}
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class LanGate:
    def __init__(self, config: Config, network_reader: Callable[[Config], NetworkIdentity] = read_network):
        self.config = config
        self.network_reader = network_reader
        self.server: asyncio.Server | None = None
        self.stopped = asyncio.Event()
        self.connections: set[asyncio.Task] = set()
        self.writers: set[asyncio.StreamWriter] = set()
        self.exit_code = 0

    def stop(self, *, unsafe: bool = False) -> None:
        if unsafe:
            self.exit_code = 1
        if self.stopped.is_set():
            return
        self.stopped.set()
        if self.server:
            self.server.close()
        for writer in tuple(self.writers):
            writer.close()
        current = asyncio.current_task()
        for task in tuple(self.connections):
            if task is not current:
                task.cancel()
        logging.info("LAN gate stopped%s", " because network identity is no longer trusted" if unsafe else "")

    async def check_network(self) -> bool:
        if self.stopped.is_set():
            return False
        try:
            identity = await asyncio.to_thread(self.network_reader, self.config)
            valid = isinstance(identity, NetworkIdentity) and identity.matches(self.config)
        except Exception:
            valid = False
        if not valid:
            self.stop(unsafe=True)
        return valid and not self.stopped.is_set()

    async def accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        upstream_writer: asyncio.StreamWriter | None = None
        if self.stopped.is_set() or len(self.connections) >= MAX_CONNECTIONS:
            await _close(writer)
            return
        self.connections.add(task)
        self.writers.add(writer)
        try:
            peer = writer.get_extra_info("peername")
            if not peer_allowed(peer, self.config) or not await self.check_network():
                return
            upstream_reader, upstream_writer = await asyncio.wait_for(asyncio.open_connection(*UPSTREAM, family=socket.AF_INET), 5)
            self.writers.add(upstream_writer)
            if self.stopped.is_set():
                return
            upstream_writer.write(proxy_header(peer, self.config))
            await asyncio.wait_for(upstream_writer.drain(), 5)
            await relay(reader, writer, upstream_reader, upstream_writer)
        except (OSError, asyncio.TimeoutError, ValueError):
            # No payload, headers, credentials, or query strings are logged.
            pass
        finally:
            writers = [writer] + ([upstream_writer] if upstream_writer else [])
            await asyncio.gather(*(_close(item) for item in writers), return_exceptions=True)
            for item in writers:
                self.writers.discard(item)
            self.connections.discard(task)

    async def monitor(self) -> None:
        while not self.stopped.is_set():
            await asyncio.sleep(CHECK_SECONDS)
            if not await self.check_network():
                return

    async def serve(self) -> int:
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signum, self.stop)
        monitor: asyncio.Task | None = None
        try:
            if not await self.check_network():
                return self.exit_code
            self.server = await asyncio.start_server(
                self.accept, str(self.config.listen_ip), self.config.listen_port,
                family=socket.AF_INET, limit=CHUNK_BYTES, backlog=MAX_CONNECTIONS,
            )
            monitor = asyncio.create_task(self.monitor())
            logging.info("LAN TLS gate listening on %s:%s (IPv4 only)", self.config.listen_ip, self.config.listen_port)
            await self.stopped.wait()
        finally:
            self.stop()
            if self.server:
                await self.server.wait_closed()
            if monitor:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)
            await asyncio.gather(*tuple(self.connections), return_exceptions=True)
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.remove_signal_handler(signum)
        return self.exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--check", action="store_true", help="Check configuration and current network identity without opening any listener")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        config = load_config(args.config)
        if args.check:
            if not read_network(config).matches(config):
                raise NetworkError("Network identity does not match")
            logging.info("LAN gate network check passed; no listener was opened")
            return 0
        return asyncio.run(LanGate(config).serve())
    except (ConfigurationError, NetworkError, OSError):
        logging.error("LAN gate could not start; verify configuration, network identity, and port availability")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
