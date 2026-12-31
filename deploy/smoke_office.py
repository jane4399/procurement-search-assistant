#!/usr/bin/env python3
"""Synthetic office-auth smoke test; NEVER run against the real office database.

The operator must supply an isolated Docker project/database and explicit consent.
All TCP connections are pinned to 127.0.0.1; TLS still verifies the office IP
against the supplied CA. No verification bypass, proxy, or external connection is
used. Only ports in 18000..19999 are accepted. A database with existing accounts
is refused before any write. Re-running requires a fresh isolated QA database.

Example, after the root agent starts the isolated QA stack:
  backend/.venv/bin/python deploy/smoke_office.py --confirm-isolated-qa

Server origins must include http://127.0.0.1:18084 and
https://10.12.32.7:18443 (or the explicitly selected QA ports).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import http.client
from http.cookies import SimpleCookie
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import ssl
import sys
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
COOKIE = "procurement_session"
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
FORBIDDEN_PORTS = {80, 443, 8000, 8080, 8443}


class SmokeFailure(Exception):
    """Messages contain only fixed test labels, never server data or secrets."""


def check(condition: bool, label: str) -> None:
    if not condition:
        raise SmokeFailure(label)


def qa_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("QA port must be an integer") from None
    if port in FORBIDDEN_PORTS or not 18000 <= port <= 19999:
        raise argparse.ArgumentTypeError("Only isolated QA ports 18000..19999 are accepted; real service ports are forbidden")
    return port


class LoopbackTLSConnection(http.client.HTTPSConnection):
    """Connect locally while verifying the certificate for the office identity."""

    def __init__(self, identity: str, port: int, context: ssl.SSLContext):
        super().__init__(identity, port, timeout=20, context=context)
        self.qa_context = context

    def connect(self) -> None:
        raw = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        try:
            self.sock = self.qa_context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


@dataclass
class Result:
    status: int
    data: object
    body: bytes
    cookies: list[str]


class Client:
    def __init__(self, port: int, *, identity: str = "127.0.0.1", context: ssl.SSLContext | None = None):
        self.port, self.identity, self.context = port, identity, context
        self.origin = f"{'https' if context else 'http'}://{identity}:{port}"
        self.cookies: dict[str, str] = {}

    def request(self, method: str, path: str, body: object = None, *,
                origin: str | None = "default", headers: dict[str, str] | None = None) -> Result:
        check(path.startswith("/") and not path.startswith("//") and not urlsplit(path).netloc,
              "refused nonlocal request path")
        connection = (LoopbackTLSConnection(self.identity, self.port, self.context) if self.context
                      else http.client.HTTPConnection("127.0.0.1", self.port, timeout=20))
        outgoing = {"Host": f"{self.identity}:{self.port}", "Accept": "application/json"}
        if self.cookies:
            outgoing["Cookie"] = "; ".join(f"{name}={value}" for name, value in self.cookies.items())
        if method not in {"GET", "HEAD"} and origin is not None:
            outgoing["Origin"] = self.origin if origin == "default" else origin
        outgoing.update(headers or {})
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            outgoing["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=encoded, headers=outgoing)
            response = connection.getresponse()
            content = response.read(MAX_RESPONSE_BYTES + 1)
            check(len(content) <= MAX_RESPONSE_BYTES, "response exceeded the QA size limit")
            cookies = [value for name, value in response.getheaders() if name.lower() == "set-cookie"]
            for header in cookies:
                parsed = SimpleCookie()
                parsed.load(header)
                for name, morsel in parsed.items():
                    if morsel["max-age"] == "0" or not morsel.value:
                        self.cookies.pop(name, None)
                    else:
                        self.cookies[name] = morsel.value
            try:
                data = json.loads(content)
            except (ValueError, UnicodeDecodeError):
                data = None
            return Result(response.status, data, content, cookies)
        finally:
            connection.close()


def expect(result: Result, status: int, label: str) -> dict:
    check(result.status == status, label)
    return result.data if isinstance(result.data, dict) else {}


def assert_session_cookie(result: Result, *, secure: bool) -> None:
    parsed = SimpleCookie()
    for header in result.cookies:
        parsed.load(header)
    check(COOKIE in parsed, "session cookie was not issued")
    cookie = parsed[COOKIE]
    check(bool(cookie["httponly"]) and cookie["samesite"].lower() == "strict" and cookie["path"] == "/",
          "session cookie lacks HttpOnly, SameSite=Strict or host-wide path")
    check(not cookie["domain"] and bool(cookie["secure"]) == secure,
          "session cookie Domain/Secure attributes are incorrect")


def smoke(args: argparse.Namespace) -> list[str]:
    check(args.confirm_isolated_qa, "refused: --confirm-isolated-qa is required")
    check(args.http_port != args.https_port, "HTTP and HTTPS QA ports must differ")
    address = ipaddress.IPv4Address(args.office_ip)
    check(any(address in ipaddress.IPv4Network(network) for network in
              ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "office TLS identity must be RFC1918 IPv4")
    context = ssl.create_default_context(cafile=str(args.ca))
    check(context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED, "TLS verification must remain enabled")
    local = Client(args.http_port)
    lan = Client(args.https_port, identity=str(address), context=context)
    passed: list[str] = []
    def done(label: str) -> None:
        passed.append(label)
        print(f"PASS {label}", flush=True)

    # Finish all read-only preflight checks before synthetic account creation.
    local_status = expect(local.request("GET", "/api/v1/auth/status"), 200, "local auth status unavailable")
    lan_status = expect(lan.request("GET", "/api/v1/auth/status"), 200, "verified TLS auth status unavailable")
    check(local_status.get("enabled") is True and lan_status.get("enabled") is True, "account auth must be enabled")
    check(local_status.get("setup_required") is True and lan_status.get("setup_required") is True,
          "refused: QA database already contains accounts; use a fresh isolated database")
    check(local_status.get("user") is None and lan_status.get("user") is None, "unexpected existing session")
    check(local_status.get("local_setup_allowed") is True and lan_status.get("local_setup_allowed") is False,
          "local/LAN setup boundaries are incorrect")
    for path in ("/api/state", "/api/v1/vendors", "/api/v1/tracking", "/docs", "/openapi.json"):
        expect(lan.request("GET", path), 401, "anonymous procurement or documentation access was not denied")
    expect(lan.request("GET", "/api/v1/health"), 200, "public health check unavailable")
    done("verified TLS and anonymous access boundaries")

    suffix = secrets.token_hex(6)
    admin_password = secrets.token_urlsafe(24)
    setup = {"username": f"qa-admin-{suffix}", "displayName": "QA Synthetic Administrator", "password": admin_password}
    expect(lan.request("POST", "/api/v1/auth/setup", setup, headers={"X-Procurement-Local": "1"}),
           403, "LAN forged local header reached setup")
    for forged_host in ("localhost", "127.0.0.1"):
        expect(lan.request("POST", "/api/v1/auth/setup", setup,
                           headers={"X-Procurement-Local": "1", "Host": forged_host}),
               403, "LAN forged Host reached setup")
    expect(local.request("POST", "/api/v1/auth/setup", setup, origin=None), 403, "setup accepted a missing Origin")
    expect(local.request("POST", "/api/v1/auth/setup", setup, origin="https://untrusted.example"),
           403, "setup accepted an unapproved Origin")
    check(expect(local.request("GET", "/api/v1/auth/status"), 200, "setup status recheck failed").get("setup_required") is True,
          "denied setup attempts created an account")
    done("setup rejects LAN spoofing and missing or hostile Origin")

    created = local.request("POST", "/api/v1/auth/setup", setup)
    administrator = expect(created, 200, "synthetic local administrator setup failed").get("user", {})
    check(administrator.get("role") == "admin", "setup did not create the administrator role")
    assert_session_cookie(created, secure=False)
    expect(local.request("POST", "/api/v1/auth/setup", setup), 409, "first administrator setup was reusable")
    login = lan.request("POST", "/api/v1/auth/login", {"username": setup["username"], "password": admin_password})
    expect(login, 200, "administrator TLS login failed")
    assert_session_cookie(login, secure=True)
    expect(lan.request("GET", "/api/v1/auth/users"), 200, "administrator management access failed")
    expect(lan.request("POST", f"/api/v1/auth/users/{administrator['id']}/disable", {}),
           409, "administrator could disable the only administrator")
    done("one-time local bootstrap, secure LAN login and admin guard")

    vendors = expect(lan.request("GET", "/api/v1/vendors?limit=3"), 200, "authenticated vendor read failed").get("vendors", [])
    check(bool(vendors), "isolated QA seed vendors are missing")
    vendor_id = vendors[0]["id"]
    anonymous = Client(args.https_port, identity=str(address), context=context)
    page = anonymous.request("GET", "/")
    check(page.status == 200, "public login shell unavailable")
    bundles = [page.body]
    for source in re.findall(rb'<script[^>]+src=["\']([^"\']+)["\']', page.body):
        source_path = source.decode("utf-8")
        check(source_path.startswith("/") and not source_path.startswith("//"), "login shell references an unexpected script origin")
        asset = anonymous.request("GET", source_path)
        check(asset.status == 200, "public login asset unavailable")
        bundles.append(asset.body)
    combined = b"\n".join(bundles)
    for value in [row["id"] for row in vendors] + ["purchase@procure.example", "invoice@procure.example"]:
        check(value.encode() not in combined, "sampled private seed identifier appeared in anonymous static assets")
    done("authenticated data reads and anonymous static seed spot-check")

    identities: dict[str, tuple[Client, dict]] = {}
    for role in ("viewer", "editor"):
        invitation = expect(lan.request("POST", "/api/v1/auth/invites",
            {"username": f"qa-{role}-{suffix}", "displayName": f"QA Synthetic {role}", "role": role}),
            200, "administrator invitation creation failed")
        token = invitation.get("token", "")
        check(isinstance(token, str) and bool(re.fullmatch(r"[A-Za-z0-9_-]{43}", token)), "invitation token format is invalid")
        person = Client(args.https_port, identity=str(address), context=context)
        acceptance = {"token": token, "password": secrets.token_urlsafe(24)}
        accepted = person.request("POST", "/api/v1/auth/accept-invite", acceptance)
        user = expect(accepted, 200, "synthetic invitation acceptance failed").get("user", {})
        check(user.get("role") == role, "invitation role was not enforced")
        assert_session_cookie(accepted, secure=True)
        expect(anonymous.request("POST", "/api/v1/auth/accept-invite", acceptance),
               400, "single-use invitation was reusable")
        identities[role] = (person, user)
    done("single-use invitations and server-assigned employee roles")

    viewer, _ = identities["viewer"]
    editor, editor_user = identities["editor"]
    search = {"query": "QA synthetic bolts", "category": "Hardware", "quantity": 1, "unit": "EA"}
    expect(viewer.request("POST", "/api/v1/search", search), 200, "viewer could not perform read-only search")
    expect(viewer.request("GET", "/api/v1/vendors"), 200, "viewer could not read vendors")
    for employee in (viewer, editor):
        expect(employee.request("GET", "/api/v1/auth/users"), 403, "non-admin could read employee management data")
        expect(employee.request("POST", "/api/v1/auth/invites",
            {"username": f"qa-forbidden-{suffix}", "displayName": "QA Forbidden", "role": "editor"}),
            403, "non-admin could create invitations")
    expect(viewer.request("POST", "/api/v1/cases", search), 403, "viewer could create a sourcing case")
    expect(viewer.request("PUT", f"/api/v1/vendors/{vendor_id}/note", {"note": "QA forbidden", "expectedVersion": 0}),
           403, "viewer could update a vendor note")
    expect(viewer.request("POST", "/api/state", {"action": "saveNote", "vendorId": vendor_id,
        "note": "QA forbidden legacy", "expectedVersion": 0}), 403, "legacy endpoint bypassed viewer restrictions")
    done("viewer read/search and backend RBAC including legacy compatibility")

    expect(editor.request("POST", "/api/v1/cases", search, origin=None), 403, "authenticated write accepted missing Origin")
    expect(editor.request("POST", "/api/v1/cases", search, origin="https://untrusted.example"),
           403, "authenticated write accepted hostile Origin")
    expect(editor.request("POST", "/api/v1/cases", search), 201, "editor could not create a synthetic sourcing case")
    note_path = f"/api/v1/vendors/{vendor_id}/note"
    note = expect(editor.request("GET", note_path), 200, "editor note read failed")["note"]
    expect(editor.request("PUT", note_path, {"note": f"QA synthetic note {suffix}", "expectedVersion": note["version"]}),
           200, "editor could not save a synthetic note")
    expect(editor.request("PUT", note_path, {"note": "QA stale write", "expectedVersion": note["version"]}),
           409, "authenticated note write bypassed version protection")
    item = expect(editor.request("POST", "/api/v1/tracking", {"usoNumber": f"QA-SECURITY-{suffix}",
        "itemNumber": "001", "query": "QA synthetic bolts", "candidateVendorIds": [vendor_id]}),
        201, "editor could not create synthetic tracking")["item"]
    detail_path = f"/api/v1/tracking/{item['id']}"
    row = expect(editor.request("GET", detail_path), 200, "synthetic tracking read failed")["vendors"][0]
    update_path = f"{detail_path}/vendors/{vendor_id}"
    expect(editor.request("PUT", update_path, {"tried": True, "result": "Has it / Quoted", "expectedVersion": row["version"]}),
           200, "editor could not update synthetic tracking")
    expect(editor.request("PUT", update_path, {"tried": True, "result": "Out of stock", "expectedVersion": row["version"]}),
           409, "authenticated tracking write bypassed version protection")
    done("editor writes, strict Origin and existing optimistic concurrency")

    expect(lan.request("POST", f"/api/v1/auth/users/{editor_user['id']}/disable", {}),
           200, "administrator could not disable a synthetic employee")
    expect(editor.request("GET", "/api/state"), 401, "disabled employee session remained usable")
    expect(viewer.request("GET", "/api/state"), 200, "disabling one employee affected another employee")
    expect(viewer.request("POST", "/api/v1/auth/logout", {}), 200, "employee logout failed")
    expect(viewer.request("GET", "/api/state"), 401, "logged-out employee retained access")
    expect(lan.request("POST", "/api/v1/auth/logout", {}), 200, "LAN administrator logout failed")
    expect(local.request("POST", "/api/v1/auth/logout", {}), 200, "local administrator logout failed")
    done("account disable and logout revoke authenticated access")
    return passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-port", type=qa_port, default=18084)
    parser.add_argument("--https-port", type=qa_port, default=18443)
    parser.add_argument("--office-ip", default="10.12.32.7", help="TLS/Host identity only; TCP is always loopback")
    parser.add_argument("--ca", type=Path, default=ROOT / "deploy/.office-tls/authority/office-ca.crt")
    parser.add_argument("--confirm-isolated-qa", action="store_true")
    args = parser.parse_args()
    try:
        passed = smoke(args)
    except SmokeFailure as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    except Exception as error:
        # No traceback, response body, request body, cookie, password or token.
        print(f"FAIL isolated QA transport or protocol error ({type(error).__name__}); no secrets printed", file=sys.stderr)
        return 1
    print(json.dumps({"result": "PASS", "groups": len(passed), "tcp_destination": "127.0.0.1",
                      "tls_verified": True, "synthetic_qa_data_only": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
