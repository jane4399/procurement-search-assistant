"""Local accounts behind the private proxy, with opaque revocable sessions.

The proxy key authenticates the proxy, never an employee. Forwarded headers are
used only after that key has been verified by the outer request guard.
"""
from datetime import datetime, timezone
import base64
import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import time
import unicodedata
from urllib.parse import urlsplit
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field, field_validator

from . import database
from .models import Contract

router = APIRouter(prefix="/api/v1/auth", tags=["Accounts"])
COOKIE_NAME = "procurement_session"
SESSION_SECONDS = 8 * 60 * 60
INVITE_SECONDS = 24 * 60 * 60
PASSWORD_ROUNDS = 600_000
PUBLIC_PATHS = {f"/api/v1/auth/{name}" for name in
                ("status", "setup", "login", "logout", "accept-invite")}
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Same algorithm and cost for an unknown or disabled account. Not an account or
# usable credential: no user is ever created with this deliberately dummy hash.
_DUMMY_SALT = b"procure-dummy-v1!"
_DUMMY_HASH = "pbkdf2_sha256$600000$" + base64.b64encode(_DUMMY_SALT).decode() + "$" + (
    hashlib.pbkdf2_hmac("sha256", b"not-a-user-password", _DUMMY_SALT, PASSWORD_ROUNDS).hex())


def enabled() -> bool:
    return os.getenv("PROCUREMENT_AUTH_REQUIRED", "0") == "1"


def allowed_origins() -> set[str]:
    return {value.strip() for value in os.getenv("PROCUREMENT_ALLOWED_ORIGINS", "").split(",") if value.strip()}


def validate_configuration():
    if not enabled():
        return
    key = os.getenv("PROCUREMENT_API_KEY", "")
    if not key and os.getenv("PROCUREMENT_ALLOW_LOCAL_AUTH", "0") != "1":
        raise RuntimeError("Account authentication requires a private proxy API key")
    origins = allowed_origins()
    if key and not origins:
        raise RuntimeError("Account authentication requires an explicit allowed-origin list")
    for origin in origins:
        parsed = urlsplit(origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                or "*" in origin):
            raise RuntimeError("Allowed origins must be exact HTTP(S) origins without paths or wildcards")


def trusted_proxy(request: Request) -> bool:
    return bool(getattr(request.state, "trusted_proxy", False))


def local_request(request: Request) -> bool:
    if trusted_proxy(request):
        return request.headers.get("x-procurement-local") == "1"
    if os.getenv("PROCUREMENT_API_KEY", ""):
        return False
    if os.getenv("PROCUREMENT_ALLOW_LOCAL_AUTH", "0") != "1":
        return False
    if any(name in request.headers for name in
           ("forwarded", "x-forwarded-for", "x-forwarded-proto", "x-procurement-local", "cf-connecting-ip")):
        return False
    try:
        return bool(request.client and ipaddress.ip_address(request.client.host).is_loopback)
    except ValueError:
        return False


def secure_request(request: Request) -> bool:
    return request.url.scheme == "https" or (trusted_proxy(request) and request.headers.get("x-forwarded-proto") == "https")


def require_transport(request: Request):
    if not secure_request(request) and not local_request(request):
        raise HTTPException(403, "Use the HTTPS office address to sign in")


def origin_allowed(request: Request) -> bool:
    origin = request.headers.get("origin", "")
    if not origin or origin == "null":
        return False
    if origin in allowed_origins():
        return True
    # Explicit development exception only. Never derive a production allowlist
    # from a client-controlled Host or Forwarded header.
    return (not os.getenv("PROCUREMENT_API_KEY", "") and local_request(request)
            and request.url.hostname in {"127.0.0.1", "::1", "localhost"}
            and origin == f"{request.url.scheme}://{request.url.netloc}")


def peer_identity(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if trusted_proxy(request):
        # The proxy overwrites this with exactly one address, never $proxy_add_x_forwarded_for.
        value = request.headers.get("x-forwarded-for", "")
        try:
            peer = str(ipaddress.ip_address(value))
        except ValueError:
            pass
    return hashlib.sha256(peer.encode()).hexdigest()


def public_user(row) -> dict:
    return {field: row[field] for field in ("id", "username", "display_name", "role")}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ROUNDS)
    return f"pbkdf2_sha256${PASSWORD_ROUNDS}${base64.b64encode(salt).decode()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or int(rounds) != PASSWORD_ROUNDS:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt, validate=True), PASSWORD_ROUNDS)
        return hmac.compare_digest(actual.hex(), expected)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def audit(db, request: Request, action: str, *, user_id=None, target_id=None, outcome="success"):
    db.execute("""INSERT INTO auth_audit(user_id,action,target_id,peer_hash,outcome,created_at)
        VALUES(?,?,?,?,?,?)""", (user_id, action, target_id, peer_identity(request), outcome, database.utc_now()))


def session_user(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE_NAME, "")
    if not token or len(token) > 256:
        return None
    with database.connection() as db:
        row = db.execute("""SELECT u.id,u.username,u.display_name,u.role FROM sessions s
            JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>? AND u.disabled=0""",
                         (token_hash(token), int(time.time()))).fetchone()
    return public_user(row) if row else None


def issue_session(db, request: Request, response: Response, user_id: str):
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    old_token = request.cookies.get(COOKIE_NAME, "")
    if old_token:
        db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(old_token),))
    db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
    db.execute("INSERT INTO sessions(token_hash,user_id,created_at,expires_at) VALUES(?,?,?,?)",
               (token_hash(token), user_id, database.utc_now(), now + SESSION_SECONDS))
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=secure_request(request), samesite="strict", path="/")


def require_enabled():
    if not enabled():
        raise HTTPException(409, "Local accounts are not enabled")


def require_admin(request: Request):
    require_enabled()
    user = getattr(request.state, "user", None)
    if not user or user["role"] != "admin":
        raise HTTPException(403, "Administrator access required")
    return user


def rate_limit(request: Request, identifier: str, *, scope="login"):
    """Reserve attempts before password work; the reservation commits on failure.

    A username+peer bucket protects one account; a peer-wide bucket also bounds
    username spraying. Counters are shared by all workers in this SQLite file.
    """
    now = int(time.time())
    peer = peer_identity(request)
    buckets = [(f"{scope}:pair:" + token_hash(identifier + "\0" + peer), 5),
               (f"{scope}:peer:" + peer, 30)]
    blocked_until = 0
    with database.connection(write=True) as db:
        db.execute("DELETE FROM auth_rate_limits WHERE resets_at<=?", (now,))
        for bucket, maximum in buckets:
            row = db.execute("SELECT attempts,resets_at FROM auth_rate_limits WHERE bucket=?", (bucket,)).fetchone()
            if row and row["attempts"] >= maximum:
                blocked_until = max(blocked_until, row["resets_at"])
        if not blocked_until:
            for bucket, _ in buckets:
                db.execute("""INSERT INTO auth_rate_limits(bucket,attempts,resets_at) VALUES(?,1,?)
                    ON CONFLICT(bucket) DO UPDATE SET attempts=attempts+1""", (bucket, now + 900))
    if blocked_until:
        raise HTTPException(429, "Too many attempts; try again later", headers={"Retry-After": str(blocked_until - now)})


class UsernameInput(Contract):
    username: str = Field(min_length=3, max_length=80)

    @field_validator("username", mode="before")
    @classmethod
    def normalize_username(cls, value):
        if not isinstance(value, str):
            raise ValueError("Username must be text")
        value = unicodedata.normalize("NFKC", value).strip().casefold()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._@+\-]{2,79}", value):
            raise ValueError("Use 3–80 letters, numbers, or . _ @ + - for a username")
        return value


class PasswordInput(Contract):
    # Password whitespace is meaningful; do not inherit Contract's text trimming.
    model_config = {"str_strip_whitespace": False}
    password: str = Field(min_length=12, max_length=128, strict=True)

    @field_validator("password")
    @classmethod
    def valid_password_text(cls, value):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise ValueError("Password must contain valid Unicode text")
        return value


class SetupInput(UsernameInput, PasswordInput):
    display_name: str = Field(min_length=1, max_length=120)

    @field_validator("display_name")
    @classmethod
    def trim_display_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Display name is required")
        return value


class LoginInput(UsernameInput):
    model_config = {"str_strip_whitespace": False}
    password: str = Field(min_length=1, max_length=128, strict=True)

    _valid_password = field_validator("password")(PasswordInput.valid_password_text.__func__)


class InviteInput(UsernameInput):
    display_name: str = Field(min_length=1, max_length=120)
    role: str = Field(pattern=r"^(editor|viewer)$")


class AcceptInviteInput(PasswordInput):
    token: str = Field(min_length=43, max_length=43, pattern=r"^[A-Za-z0-9_-]{43}$", strict=True)


@router.get("/status")
def status(request: Request):
    active = enabled()
    with database.connection() as db:
        needs_setup = active and not db.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return {"enabled": active, "setup_required": bool(needs_setup),
            "local_setup_allowed": active and local_request(request),
            "access_url": os.getenv("PROCUREMENT_ACCESS_URL", ""),
            "user": getattr(request.state, "user", None) if active else None}


@router.post("/setup")
def setup(body: SetupInput, request: Request, response: Response):
    require_enabled()
    if not local_request(request):
        raise HTTPException(403, "Initial administrator setup is available only on this Mac's local address")
    rate_limit(request, "first-admin", scope="setup")
    encoded = hash_password(body.password)
    with database.connection(write=True) as db:
        if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise HTTPException(409, "Administrator setup has already been completed")
        user = {"id": str(uuid.uuid4()), "username": body.username,
                "display_name": body.display_name, "role": "admin"}
        now = database.utc_now()
        db.execute("""INSERT INTO users(id,username,display_name,password_hash,role,created_at,last_login_at)
            VALUES(?,?,?,?,?,?,?)""", (user["id"], body.username, body.display_name, encoded, "admin", now, now))
        issue_session(db, request, response, user["id"])
        audit(db, request, "account.setup", user_id=user["id"])
    return {"user": user}


@router.post("/login")
def login(body: LoginInput, request: Request, response: Response):
    require_enabled()
    require_transport(request)
    rate_limit(request, body.username)
    with database.connection() as db:
        row = db.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
    # Do the full password work even when this username does not exist/is disabled.
    valid = verify_password(body.password, row["password_hash"] if row and not row["disabled"] else _DUMMY_HASH)
    with database.connection(write=True) as db:
        current = db.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
        # Recheck after hashing: an admin may disable the account concurrently.
        if not valid or not row or not current or current["disabled"] or current["password_hash"] != row["password_hash"]:
            audit(db, request, "account.login", user_id=current["id"] if current else None, outcome="denied")
            denied = True
        else:
            denied = False
            db.execute("UPDATE users SET last_login_at=? WHERE id=?", (database.utc_now(), current["id"]))
            issue_session(db, request, response, current["id"])
            audit(db, request, "account.login", user_id=current["id"])
            user = public_user(current)
    if denied:
        raise HTTPException(401, "Invalid username or password")
    return {"user": user}


@router.post("/logout")
def logout(request: Request, response: Response):
    require_enabled()
    with database.connection(write=True) as db:
        token = request.cookies.get(COOKIE_NAME, "")
        if token:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
        user = getattr(request.state, "user", None)
        audit(db, request, "account.logout", user_id=user["id"] if user else None)
    response.delete_cookie(COOKIE_NAME, path="/", httponly=True,
                           secure=secure_request(request), samesite="strict")
    return {"ok": True}


@router.get("/users")
def users(request: Request):
    require_admin(request)
    with database.connection() as db:
        rows = db.execute("SELECT id,username,display_name,role,disabled,created_at,last_login_at FROM users ORDER BY username").fetchall()
    return {"users": [dict(row) | {"disabled": bool(row["disabled"])} for row in rows]}


@router.post("/invites")
def invite(body: InviteInput, request: Request):
    admin = require_admin(request)
    now = int(time.time())
    token = secrets.token_urlsafe(32)
    with database.connection(write=True) as db:
        if db.execute("SELECT 1 FROM users WHERE username=?", (body.username,)).fetchone():
            raise HTTPException(409, "This username is already registered")
        # A newly issued invitation replaces outstanding invitations for this name.
        db.execute("DELETE FROM invites WHERE username=? AND consumed_at IS NULL", (body.username,))
        db.execute("""INSERT INTO invites(token_hash,username,display_name,role,created_by,created_at,expires_at)
            VALUES(?,?,?,?,?,?,?)""", (token_hash(token), body.username, body.display_name, body.role,
                                      admin["id"], database.utc_now(), now + INVITE_SECONDS))
        audit(db, request, "account.invite", user_id=admin["id"])
    return {"token": token, "expires_at": datetime.fromtimestamp(now + INVITE_SECONDS, timezone.utc).isoformat()}


@router.post("/accept-invite")
def accept_invite(body: AcceptInviteInput, request: Request, response: Response):
    require_enabled()
    require_transport(request)
    rate_limit(request, "invite-accept", scope="invite")
    encoded = hash_password(body.password)
    with database.connection(write=True) as db:
        invitation = db.execute("""SELECT i.* FROM invites i JOIN users u ON u.id=i.created_by
            WHERE i.token_hash=? AND i.consumed_at IS NULL AND i.expires_at>? AND u.disabled=0 AND u.role='admin'""",
                                (token_hash(body.token), int(time.time()))).fetchone()
        if not invitation or db.execute("SELECT 1 FROM users WHERE username=?", (invitation["username"],)).fetchone():
            raise HTTPException(400, "Invitation is invalid, expired, or already used")
        user = {"id": str(uuid.uuid4()), "username": invitation["username"],
                "display_name": invitation["display_name"], "role": invitation["role"]}
        now = database.utc_now()
        db.execute("""INSERT INTO users(id,username,display_name,password_hash,role,created_at,last_login_at)
            VALUES(?,?,?,?,?,?,?)""", (user["id"], user["username"], user["display_name"], encoded, user["role"], now, now))
        db.execute("UPDATE invites SET consumed_at=? WHERE token_hash=?", (now, token_hash(body.token)))
        issue_session(db, request, response, user["id"])
        audit(db, request, "account.accept_invite", user_id=user["id"])
    return {"user": user}


@router.post("/users/{user_id}/disable")
def disable_user(user_id: str, request: Request):
    admin = require_admin(request)
    with database.connection(write=True) as db:
        user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(404, "User not found")
        if user_id == admin["id"]:
            raise HTTPException(409, "You cannot disable your own account")
        if user["role"] == "admin" and not user["disabled"] and db.execute("SELECT count(*) FROM users WHERE role='admin' AND disabled=0").fetchone()[0] <= 1:
            raise HTTPException(409, "The last administrator cannot be disabled")
        db.execute("UPDATE users SET disabled=1 WHERE id=?", (user_id,))
        db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        audit(db, request, "account.disable", user_id=admin["id"], target_id=user_id)
    return {"ok": True}
