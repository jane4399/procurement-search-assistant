"""Isolated tests: no Wi-Fi changes and no real production listener or database."""
import asyncio
from dataclasses import replace
import importlib.util
import ipaddress
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("lan_gate", Path(__file__).with_name("lan_gate.py"))
gate = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = gate
SPEC.loader.exec_module(gate)

RAW = {"interface": "en0", "listen_ip": "192.168.48.74", "listen_port": 8443,
       "allowed_cidr": "192.168.48.0/24", "gateway_ip": "192.168.48.254",
       "gateway_mac": "02:00:00:00:00:01"}
CONFIG = gate.Config.parse(RAW)
IDENTITY = gate.NetworkIdentity(CONFIG.interface, CONFIG.listen_ip, CONFIG.allowed_cidr,
                                CONFIG.gateway_ip, CONFIG.gateway_mac)
ROUTE = "   route to: default\ndestination: default\n       mask: default\n    gateway: 192.168.48.254\n  interface: en0\n"
INTERFACE = "en0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500\n\tinet 192.168.48.74 netmask 0xffffff00 broadcast 192.168.48.255\n\tstatus: active\n"
ARP = "? (192.168.48.254) at 02:00:00:00:00:01 on en0 ifscope [ethernet]\n"


class ConfigurationTests(unittest.TestCase):
    def test_explicit_private_configuration(self):
        self.assertEqual(CONFIG.listen_ip, ipaddress.IPv4Address("192.168.48.74"))
        self.assertEqual(gate.UPSTREAM, ("127.0.0.1", 9443))

    def test_unsafe_configuration_rejected(self):
        for change in ({"listen_ip": "0.0.0.0"}, {"listen_ip": "::"}, {"listen_ip": "127.0.0.1"},
                       {"listen_ip": "192.168.48.0"}, {"listen_ip": "192.168.48.255"},
                       {"listen_ip": "192.168.48.254"}, {"listen_port": 443}, {"listen_port": True},
                       {"listen_ip": 3232235850}, {"interface": "en0; echo bad"},
                       {"allowed_cidr": "192.168.0.0/16"}, {"allowed_cidr": "192.168.48.74/24"},
                       {"gateway_ip": "8.8.8.8"}, {"gateway_mac": "ff:ff:ff:ff:ff:ff"},
                       {"gateway_mac": "00:00:00:00:00:00"}, {"upstream": "example.com:443"}):
            with self.subTest(change=change), self.assertRaises(gate.ConfigurationError):
                gate.Config.parse(RAW | change)
        with self.assertRaises(gate.ConfigurationError):
            gate.Config.parse(RAW | {"listen_ip": "100.64.0.2", "gateway_ip": "100.64.0.1", "allowed_cidr": "100.64.0.0/24"})

    def test_duplicate_keys_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(RAW)[:-1] + ', "listen_ip": "192.168.48.75"}', encoding="utf-8")
            with self.assertRaises(gate.ConfigurationError):
                gate.load_config(path)

    def test_direct_peer_boundaries(self):
        for address in ("192.168.48.1", "192.168.48.74", "192.168.48.253"):
            self.assertTrue(gate.peer_allowed((address, 50000), CONFIG))
        for address in ("192.168.48.0", "192.168.48.255", "192.168.48.254", "192.168.0.99",
                        "127.0.0.1", "8.8.8.8", "::1", "::ffff:192.168.48.5", "192.168.48.3\r\n"):
            self.assertFalse(gate.peer_allowed((address, 50000), CONFIG))
        for peer in (None, ("192.168.48.5", 0), ("192.168.48.5", True), ("192.168.48.5", 65536),
                     ("192.168.48.5", 50000, 0, 0)):
            self.assertFalse(gate.peer_allowed(peer, CONFIG))

    def test_proxy_header_uses_real_peer_and_fixed_destination(self):
        self.assertEqual(gate.proxy_header(("192.168.48.12", 49321), CONFIG),
                         b"PROXY TCP4 192.168.48.12 192.168.48.74 49321 8443\r\n")
        with self.assertRaises(ValueError):
            gate.proxy_header(("8.8.8.8", 443), CONFIG)


class IdentityTests(unittest.TestCase):
    def test_check_cli_never_starts_listener(self):
        with patch.object(sys, "argv", ["lan_gate.py", "--config", "/test/config.json", "--check"]), \
                patch.object(gate, "load_config", return_value=CONFIG), \
                patch.object(gate, "read_network", return_value=IDENTITY), \
                patch.object(gate.LanGate, "serve", side_effect=AssertionError("must not start")):
            self.assertEqual(gate.main(), 0)
        with patch.object(sys, "argv", ["lan_gate.py", "--config", "/test/config.json", "--check"]), \
                patch.object(gate, "load_config", return_value=CONFIG), \
                patch.object(gate, "read_network", return_value=replace(IDENTITY, interface="en1")), \
                patch.object(gate.LanGate, "serve", side_effect=AssertionError("must not start")), \
                self.assertLogs(level="ERROR"):
            self.assertEqual(gate.main(), 1)

    def test_macos_identity(self):
        self.assertEqual(gate.parse_network(ROUTE, INTERFACE, ARP, CONFIG), IDENTITY)
        self.assertEqual(gate.normalize_mac("02:4:00:00:00:01"), "02:04:00:00:00:01")

    def test_interface_gateway_mac_ip_and_subnet_are_all_pinned(self):
        for field, value in (("interface", "en1"), ("local_ip", ipaddress.IPv4Address("192.168.48.75")),
                             ("network", ipaddress.IPv4Network("192.168.0.0/16")),
                             ("gateway_ip", ipaddress.IPv4Address("192.168.48.1")),
                             ("gateway_mac", "02:00:00:00:00:02")):
            self.assertFalse(replace(IDENTITY, **{field: value}).matches(CONFIG))

    def test_unknown_ambiguous_or_inactive_identity_rejected(self):
        cases = [(ROUTE + "gateway: 192.168.48.1\n", INTERFACE, ARP),
                 (ROUTE, INTERFACE.replace("status: active", "status: inactive"), ARP),
                 (ROUTE, INTERFACE.replace("UP,", ""), ARP),
                 (ROUTE, INTERFACE + "inet 192.168.48.75 netmask 0xffffff00\n", ARP),
                 (ROUTE, INTERFACE, "? (192.168.48.254) at (incomplete) on en0 ifscope [ethernet]"),
                 (ROUTE, INTERFACE, ARP.replace("on en0", "on en1")),
                 (ROUTE, INTERFACE, ARP + ARP)]
        for values in cases:
            with self.subTest(values=values), self.assertRaises(gate.NetworkError):
                gate.parse_network(*values, CONFIG)

    def test_command_uses_no_shell_and_fails_on_stderr(self):
        with patch.object(gate.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ROUTE, "warning")) as run:
            with self.assertRaises(gate.NetworkError):
                gate._command(["/sbin/route", "-n", "get", "default"])
            self.assertNotIn("shell", run.call_args.kwargs)
            self.assertEqual(run.call_args.kwargs["timeout"], 2)


class GateTests(unittest.IsolatedAsyncioTestCase):
    async def test_identity_change_closes_listener_and_active_streams(self):
        current = [IDENTITY]
        instance = gate.LanGate(CONFIG, lambda _: current[0])
        self.assertTrue(await instance.check_network())

        class CloseRecorder:
            closed = False

            def close(self):
                self.closed = True

        server, writer = CloseRecorder(), CloseRecorder()
        instance.server = server
        instance.writers.add(writer)
        worker = asyncio.create_task(asyncio.sleep(60))
        instance.connections.add(worker)
        current[0] = replace(IDENTITY, gateway_mac="02:00:00:00:00:02")
        self.assertFalse(await instance.check_network())
        await asyncio.gather(worker, return_exceptions=True)
        self.assertTrue(instance.stopped.is_set())
        self.assertTrue(server.closed)
        self.assertTrue(writer.closed)
        self.assertTrue(worker.cancelled())
        self.assertEqual(instance.exit_code, 1)

    async def test_unknown_identity_fails_closed(self):
        def unknown(_):
            raise gate.NetworkError("ARP is incomplete")
        instance = gate.LanGate(CONFIG, unknown)
        self.assertFalse(await instance.check_network())
        self.assertEqual(instance.exit_code, 1)

    async def test_listener_is_explicit_ipv4_only(self):
        class Server:
            def close(self):
                pass

            async def wait_closed(self):
                pass

        instance = gate.LanGate(CONFIG, lambda _: IDENTITY)

        async def start(*args, **kwargs):
            self.assertEqual(args[1:3], ("192.168.48.74", 8443))
            self.assertEqual(kwargs["family"], socket.AF_INET)
            asyncio.get_running_loop().call_soon(instance.stop)
            return Server()

        with patch.object(gate.asyncio, "start_server", side_effect=start):
            self.assertEqual(await instance.serve(), 0)

    async def test_bidirectional_tcp_forwarding_without_tls_termination(self):
        # Socket operations use ephemeral loopback ports; production bind/upstream
        # policy is unchanged. TLS-like bytes remain byte-for-byte identical.
        relays = []
        received = asyncio.Future()

        async def echo(reader, writer):
            try:
                header = await reader.readline()
                payload = await reader.readexactly(8)
                received.set_result((header, payload))
                writer.write(b"\x16\x03\x03reply")
                await writer.drain()
                await reader.read()
            finally:
                await gate._close(writer)

        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        upstream_port = upstream.sockets[0].getsockname()[1]

        async def forward(reader, writer):
            relays.append(asyncio.current_task())
            other_reader, other_writer = await asyncio.open_connection("127.0.0.1", upstream_port)
            try:
                other_writer.write(gate.proxy_header(("192.168.48.12", 49321), CONFIG))
                await other_writer.drain()
                await gate.relay(reader, writer, other_reader, other_writer)
            finally:
                await asyncio.gather(gate._close(writer), gate._close(other_writer))

        listener = await asyncio.start_server(forward, "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", listener.sockets[0].getsockname()[1])
            writer.write(b"\x16\x03\x03hello")
            await writer.drain()
            self.assertEqual(await asyncio.wait_for(reader.readexactly(8), 2), b"\x16\x03\x03reply")
            header, payload = await asyncio.wait_for(received, 2)
            self.assertEqual(header, gate.proxy_header(("192.168.48.12", 49321), CONFIG))
            self.assertEqual(payload, b"\x16\x03\x03hello")
            await gate._close(writer)
            await asyncio.wait_for(asyncio.gather(*relays), 2)
        finally:
            listener.close()
            upstream.close()
            await listener.wait_closed()
            await upstream.wait_closed()

    async def test_idle_timeout_cancels_both_pumps(self):
        client_reader, upstream_reader = asyncio.StreamReader(), asyncio.StreamReader()

        class Sink:
            def write(self, data):
                pass

            async def drain(self):
                pass

        with patch.object(gate, "IDLE_SECONDS", 0.01):
            await asyncio.wait_for(gate.relay(client_reader, Sink(), upstream_reader, Sink()), 1)


if __name__ == "__main__":
    unittest.main()
