"""Cryptographic key and FastAPI request authentication helpers.

See docs/CODING_STYLE.md Sections 5.2, 12.3.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass

from fastapi import Header, HTTPException, Request

from config.env_file import remove_retired_keys
from config.settings import read_secret_file, settings

logger = logging.getLogger(__name__)

WEB_SESSION_COOKIE = "north_web_session"
_WEB_SESSION_TTL_SECONDS = 12 * 60 * 60


@dataclass(frozen=True)
class WebSession:
    token: str
    csrf: str
    expires_at: float


_web_sessions: dict[str, WebSession] = {}


def issue_web_session() -> WebSession:
    """Create an invisible, short-lived session for the loopback web UI."""
    now = time.time()
    expired = [token for token, session in _web_sessions.items() if session.expires_at <= now]
    for token in expired:
        _web_sessions.pop(token, None)
    session = WebSession(
        token=secrets.token_urlsafe(32),
        csrf=secrets.token_urlsafe(24),
        expires_at=now + _WEB_SESSION_TTL_SECONDS,
    )
    _web_sessions[session.token] = session
    return session


# Being on the same machine is not being the owner. Any local process, another
# OS user's included, could POST /web/session and drive north (issue #76,
# finding P1: user "nobody", who cannot read secret.key, switched north to yolo
# and ran tasks on the owner's key). A browser is signed in once, by a one-time
# pairing token only the owner can get (`north web` asks for it with the
# secret), and is then remembered (web/browser_keys.py).
_PAIRING_TTL_SECONDS = 10 * 60
_pairings: dict[str, float] = {}


def issue_pairing() -> tuple[str, float]:
    """A one-time token that signs one browser in, and when it stops working."""
    now = time.time()
    for token in [token for token, expires_at in _pairings.items() if expires_at <= now]:
        _pairings.pop(token, None)
    token = secrets.token_urlsafe(32)
    _pairings[token] = now + _PAIRING_TTL_SECONDS
    return token, _pairings[token]


def consume_pairing(token: str) -> bool:
    """Whether *token* is a live pairing token. It works once."""
    expires_at = _pairings.pop(token, 0.0)
    return expires_at > time.time()


def keep_home_private() -> None:
    """Make north's home a folder only its owner can enter.

    It was 0755 with every database 0644 inside, so conversations and memory were
    readable by any local user whenever the parent folder was. A secret an older
    north saved in its .env and nothing reads now is removed too (`RETIRED_KEYS`).
    """
    home = settings.north_home
    try:
        status = home.stat()
        if hasattr(os, "getuid") and status.st_uid == os.getuid() and status.st_mode & 0o077:
            home.chmod(0o700)
    except OSError:
        logger.warning("could not make %s private", home, exc_info=True)
    try:
        if removed := remove_retired_keys(home):
            logger.info("Removed %s from %s: north no longer uses them", ", ".join(removed), home / ".env")
    except OSError:
        logger.warning("could not remove retired keys from %s", home / ".env", exc_info=True)


def _loopback_request(request: Request) -> bool:
    return (request.url.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def validate_web_session(request: Request, csrf: str | None = None) -> bool:
    """Validate an automatically issued loopback browser session."""
    if not _loopback_request(request):
        return False
    token = request.cookies.get(WEB_SESSION_COOKIE, "")
    session = _web_sessions.get(token)
    if session is None or session.expires_at <= time.time():
        _web_sessions.pop(token, None)
        return False
    if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        if not csrf or not secrets.compare_digest(csrf, session.csrf):
            return False
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return False
    return True


def generate_secret() -> str:
    """Generate a cryptographically secure random token."""
    return secrets.token_hex(32)


def load_secret() -> str:
    """Load the shared secret from north_home, creating it if it does not exist."""
    secret_file = settings.north_home / "secret.key"
    if secret_file.exists():
        return read_secret_file(secret_file)

    settings.north_home.mkdir(parents=True, exist_ok=True)
    secret = generate_secret()
    try:
        # Exclusive create - raises FileExistsError if another process won the race.
        with secret_file.open("x") as f:
            f.write(secret)
        secret_file.chmod(0o600)
    except FileExistsError:
        return read_secret_file(secret_file)
    return secret


def effective_secret() -> str:
    """This home's secret as it is now, for the server and the CLI alike: the environment, then the key file."""
    return settings.north_secret or load_secret()


# Domain-separated, so an answer to a proof request is never usable as anything else.
_PROOF_CONTEXT = b"north-server-proof:"


def server_proof(nonce: str, secret: str | None = None) -> str:
    """Proof that whoever computed it holds this home's secret, without the secret leaving it.

    The CLI sends a fresh nonce and checks the answer before it sends the secret
    itself: a listener that is not this north cannot answer, and gets nothing.
    """
    key = (secret or effective_secret()).encode("utf-8")
    return hmac.new(key, _PROOF_CONTEXT + nonce.encode("utf-8"), hashlib.sha256).hexdigest()


def verify_secret(secret_to_verify: str) -> bool:
    """Verify if the provided secret matches the canonical shared secret."""
    stored_secret = settings.secret
    if not stored_secret:
        stored_secret = load_secret()
    if secrets.compare_digest(secret_to_verify, stored_secret):
        return True

    # The server caches file-backed secrets for performance. If the key file was
    # rotated while this process stayed alive, retry once from disk and refresh
    # the cache so running servers accept the new key without a restart.
    if settings.north_secret:
        return False
    refreshed_secret = settings.reread_secret()
    return bool(refreshed_secret) and secrets.compare_digest(secret_to_verify, refreshed_secret)


async def verify_api_access(
    request: Request,
    x_north_secret: str | None = Header(default=None),
    x_north_csrf: str | None = Header(default=None),
) -> None:
    """Accept either the CLI's master-secret header or a local web session."""
    if x_north_secret and verify_secret(x_north_secret):
        return
    if validate_web_session(request, x_north_csrf):
        return
    raise HTTPException(status_code=403, detail="Invalid credentials.")
