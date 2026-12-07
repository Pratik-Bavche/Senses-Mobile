"""Cryptographic helpers for pairing codes and short-lived signed access tokens."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Literal, Tuple

DeviceRole = Literal["laptop", "mobile"]

# Unambiguous uppercase alphabet (omits 0/O, 1/I) for manual entry on mobile.
_PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_PAIRING_CODE_LENGTH = 6


class TokenValidationError(Exception):
    """Raised when an access token is malformed, expired, or has an invalid signature."""


@dataclass(frozen=True)
class TokenClaims:
    """Verified claims extracted from a short-lived device access token."""

    device_id: str
    role: DeviceRole
    pair_id: str
    laptop_id: str
    issued_at: int
    expires_at: int
    token_id: str


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def generate_pairing_code() -> str:
    """Generate a single-use, human-typeable pairing code."""
    return "".join(secrets.choice(_PAIRING_ALPHABET) for _ in range(_PAIRING_CODE_LENGTH))


def generate_refresh_token() -> str:
    """Generate an opaque cryptographically random refresh token."""
    return secrets.token_urlsafe(32)


def hash_token(raw_token: str) -> str:
    """Hash an opaque token before storing it in memory."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_access_token(
    *,
    secret: bytes,
    device_id: str,
    role: DeviceRole,
    pair_id: str,
    laptop_id: str,
    ttl_seconds: int,
) -> Tuple[str, int]:
    """Create a short-lived HMAC-SHA256 signed JWT-format access token."""
    now = int(time.time())
    expires_at = now + ttl_seconds
    header = {"alg": "HS256", "typ": "JWT"}
    payload: Dict[str, Any] = {
        "sub": device_id,
        "role": role,
        "pair_id": pair_id,
        "laptop_id": laptop_id,
        "iat": now,
        "exp": expires_at,
        "jti": secrets.token_hex(12),
    }
    encoded_header = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    encoded_payload = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{encoded_header}.{encoded_payload}".encode("ascii")
    signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
    token = f"{encoded_header}.{encoded_payload}.{_b64url_encode(signature)}"
    return token, expires_at


def verify_access_token(token: str, *, secret: bytes, expected_role: DeviceRole) -> TokenClaims:
    """Verify signature, expiration, structure, and role of an access token."""
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenValidationError("Malformed access token.")

    encoded_header, encoded_payload, encoded_sig = parts
    signing_input = f"{encoded_header}.{encoded_payload}".encode("ascii")
    expected_sig = hmac.new(secret, signing_input, hashlib.sha256).digest()

    try:
        provided_sig = _b64url_decode(encoded_sig)
        header = json.loads(_b64url_decode(encoded_header).decode("utf-8"))
        payload = json.loads(_b64url_decode(encoded_payload).decode("utf-8"))
    except Exception as exc:
        raise TokenValidationError("Invalid token encoding.") from exc

    if not hmac.compare_digest(expected_sig, provided_sig):
        raise TokenValidationError("Invalid token signature.")

    if header.get("alg") != "HS256" or header.get("typ") != "JWT":
        raise TokenValidationError("Unsupported token header.")

    now = int(time.time())
    exp = payload.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool) or exp <= now:
        raise TokenValidationError("Access token has expired.")

    role = payload.get("role")
    if role != expected_role:
        raise TokenValidationError(f"Token role mismatch: expected {expected_role}.")

    device_id = payload.get("sub")
    pair_id = payload.get("pair_id")
    laptop_id = payload.get("laptop_id")
    iat = payload.get("iat")
    jti = payload.get("jti")
    if (
        not isinstance(device_id, str)
        or not device_id
        or not isinstance(pair_id, str)
        or not pair_id
        or not isinstance(laptop_id, str)
        or not laptop_id
        or not isinstance(jti, str)
        or not jti
        or not isinstance(iat, int)
        or isinstance(iat, bool)
    ):
        raise TokenValidationError("Token is missing required claims.")

    return TokenClaims(
        device_id=device_id,
        role=expected_role,
        pair_id=pair_id,
        laptop_id=laptop_id,
        issued_at=iat,
        expires_at=exp,
        token_id=jti,
    )
