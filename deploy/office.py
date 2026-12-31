#!/usr/bin/env python3
"""Prepare a private Mac office endpoint; never alter router/firewall/trust settings."""
from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
TLS = ROOT / "deploy/.office-tls"
OFFICE_ENV = ROOT / "deploy/.env.office"
PRIVATE_ENV = ROOT / "backend/.env.local"
BACKUPS = ROOT / "backend/data/office-backups"


def run(args: list[str], *, input: str | None = None) -> str:
    result = subprocess.run(args, input=input, text=True, capture_output=True, cwd=ROOT)
    if result.returncode:
        # Never print docker's expanded environment or commands containing secrets.
        raise RuntimeError(f"{Path(args[0]).name} failed: {result.stderr.strip()[-1500:]}")
    return result.stdout.strip()


def private_write(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8") as output:
        os.chmod(path, 0o600)
        output.write(content)


def office_config(path: Path | None = None, prefix: str = "PROCUREMENT_OFFICE") -> dict[str, str]:
    path = OFFICE_ENV if path is None else path
    if not path.is_file():
        raise RuntimeError("Private LAN configuration missing; run prepare first.")
    result = dict(line.split("=", 1) for line in path.read_text().splitlines()
                  if line and not line.startswith("#"))
    validate_address(result[f"{prefix}_IP"], result[f"{prefix}_HOSTNAME"])
    return result


def validate_address(address: str, hostname: str) -> None:
    ip = ipaddress.IPv4Address(address)
    # Only RFC1918 LAN addresses, not arbitrary 'private' special-use addresses.
    if not any(ip in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Use an RFC1918 office LAN IPv4 address.")
    if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.local", hostname):
        raise ValueError("Use the Mac's existing .local hostname.")


def compose(*args: str, office: bool = False) -> list[str]:
    cmd = ["docker", "compose", "--env-file", str(PRIVATE_ENV)]
    if office:
        cmd += ["--env-file", str(OFFICE_ENV), "-f", "compose.yaml", "-f", "compose.office.yaml"]
    return cmd + list(args)


def prepare(address: str, hostname: str, *, tls_dir: Path | None = None,
            env_path: Path | None = None, prefix: str = "PROCUREMENT_OFFICE") -> None:
    if prefix not in {"PROCUREMENT_OFFICE", "PROCUREMENT_HOME"}:
        raise ValueError("Unknown private LAN profile")
    label = "Home" if prefix == "PROCUREMENT_HOME" else "Office"
    tls = TLS if tls_dir is None else tls_dir
    env = OFFICE_ENV if env_path is None else env_path
    validate_address(address, hostname)
    if env.exists():
        previous = office_config(env, prefix)
        if (previous[f"{prefix}_IP"], previous[f"{prefix}_HOSTNAME"]) != (address, hostname):
            raise RuntimeError("LAN address changed. Review bindings/certificate before replacing existing configuration.")
    for directory in (tls, tls / "authority", tls / "server"):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(directory, 0o700)
    ca_key, ca_cert = tls / "authority/ca.key", tls / "authority/office-ca.crt"
    leaf_key, leaf_cert = tls / "server/server.key", tls / "server/server.crt"
    with tempfile.TemporaryDirectory(prefix="procure-cert-") as temporary:
        temp = Path(temporary)
        ca_config = temp / "ca.cnf"
        private_write(ca_config, f"[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n[dn]\nCN=Demo Procurement {label} Local CA\n[ca]\nbasicConstraints=critical,CA:TRUE,pathlen:0\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n")
        if not ca_key.exists() and not ca_cert.exists():
            run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256", "-days", "1825", "-config", str(ca_config), "-keyout", str(ca_key), "-out", str(ca_cert)])
        elif not (ca_key.exists() and ca_cert.exists()):
            raise RuntimeError("Incomplete CA files. Do not silently replace an existing CA.")
        if not leaf_key.exists() and not leaf_cert.exists():
            csr, extensions = temp / "server.csr", temp / "server.ext"
            private_write(extensions, f"basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:{address},DNS:{hostname}\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n")
            run(["openssl", "req", "-new", "-newkey", "rsa:3072", "-nodes", "-sha256", "-subj", f"/CN={hostname}", "-keyout", str(leaf_key), "-out", str(csr)])
            run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key), "-set_serial", "0x" + uuid.uuid4().hex, "-days", "300", "-sha256", "-extfile", str(extensions), "-out", str(leaf_cert)])
        elif not (leaf_key.exists() and leaf_cert.exists()):
            raise RuntimeError("Incomplete server certificate files; manual review required.")
    for path in (ca_key, ca_cert, leaf_key, leaf_cert):
        os.chmod(path, 0o600)
    run(["openssl", "verify", "-CAfile", str(ca_cert), str(leaf_cert)])
    run(["openssl", "x509", "-checkend", "2592000", "-noout", "-in", str(leaf_cert)])
    certificate = run(["openssl", "x509", "-text", "-noout", "-in", str(leaf_cert)])
    if f"IP Address:{address}" not in certificate or f"DNS:{hostname}" not in certificate:
        raise RuntimeError("Certificate does not match the office address.")
    if not env.exists():
        private_write(env, f"{prefix}_IP={address}\n{prefix}_HOSTNAME={hostname}\n")
    print(f"Prepared only; no listener opened. {label} URL: https://{address}:8443")
    print(f"Public CA certificate (share only this certificate, never .key): {ca_cert}")
    print(run(["openssl", "x509", "-in", str(ca_cert), "-noout", "-fingerprint", "-sha256", "-enddate"]))


def backup() -> None:
    BACKUPS.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(BACKUPS, 0o700)
    suffix = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    remote = f"/var/lib/procure/office-backup-{suffix}.sqlite"
    target = BACKUPS / f"procurement-{suffix}.sqlite"
    # SQLite's backup API includes committed WAL state while writers are active.
    script = f"""import sqlite3,os
with sqlite3.connect('file:/var/lib/procure/procure.db?mode=ro',uri=True) as source:
    with sqlite3.connect({remote!r}) as destination:
        source.backup(destination)
        assert destination.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
os.chmod({remote!r},0o600)
"""
    run(compose("exec", "-T", "api", "python", "-c", script))
    run(compose("cp", f"api:{remote}", str(target)))
    os.chmod(target, 0o600)
    run(compose("exec", "-T", "api", "python", "-c", f"from pathlib import Path; Path({remote!r}).unlink()"))
    print(f"Consistent database backup: {target}")


def verify_account_image() -> None:
    # Newer FastAPI versions retain included routers lazily in app.routes;
    # OpenAPI expansion checks the effective routes rather than their wrappers.
    run(["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", "--entrypoint", "python", "procurement-sample:local",
         "-c", "from app import auth; from app.main import app; assert auth.PASSWORD_ROUNDS >= 600000; assert '/api/v1/auth/status' in app.openapi()['paths']"])


def start(confirmed: bool) -> None:
    if not confirmed:
        raise RuntimeError("Confirm this is the office network with --office-network-confirmed. No listener opened.")
    config = office_config()
    address = config["PROCUREMENT_OFFICE_IP"]
    network = run(["/sbin/ifconfig"])
    if not re.search(r"\binet " + re.escape(address) + r"\s", network):
        raise RuntimeError(f"This Mac no longer has {address}; refusing to bind another interface.")
    prepare(address, config["PROCUREMENT_OFFICE_HOSTNAME"])
    # Do not expose an old, pre-account image merely because it has the same tag.
    verify_account_image()
    backup()
    print(run(compose("up", "-d", office=True)))
    # A bind-mounted template or the API container IP can change without Compose
    # recreating nginx; restart re-renders its config and resolves the new API IP.
    print(run(compose("restart", "web", office=True)))
    print(run(compose("ps", office=True)))
    print(f"Office endpoint: https://{address}:8443 (trusted certificate and employee login required)")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--ip", required=True)
    prep.add_argument("--hostname", required=True)
    begin = sub.add_parser("start")
    begin.add_argument("--office-network-confirmed", action="store_true")
    sub.add_parser("backup")
    sub.add_parser("status")
    sub.add_parser("stop")
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.ip, args.hostname)
        elif args.command == "start":
            start(args.office_network_confirmed)
        elif args.command == "backup":
            backup()
        elif args.command == "stop":
            print(run(compose("down", office=True)))  # Intentionally retains all volumes.
        else:
            print(run(compose("ps", office=True)))
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
