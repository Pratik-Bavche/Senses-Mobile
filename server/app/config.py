"""Configuration loaded from environment variables for the SENSES AI backend."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import List

from dotenv import load_dotenv

logger = logging.getLogger("senses.config")

# Load server/.env if present without overriding real environment variables.
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=_ENV_PATH, override=False)


def _get_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Environment variable {name} must be an integer, got {raw!r}.") from exc
    if value < minimum:
        raise RuntimeError(f"Environment variable {name} must be >= {minimum}, got {value}.")
    return value


@dataclass(frozen=True)
class Settings:
    """Immutable runtime settings for the SENSES AI relay server."""

    env: str
    host: str
    port: int
    token_secret: bytes
    bootstrap_key: str
    access_token_ttl_seconds: int
    refresh_token_ttl_seconds: int
    pairing_code_ttl_seconds: int
    max_message_bytes: int
    max_text_length: int
    ack_timeout_seconds: int
    auth_timeout_seconds: int
    allowed_origins: List[str]


def load_settings() -> Settings:
    """Load and validate server settings from environment variables."""
    env = os.getenv("SENSES_ENV", "development").strip().lower()
    host = os.getenv("SENSES_HOST", "0.0.0.0").strip()
    port = _get_int("PORT", _get_int("SENSES_PORT", 8000, minimum=1), minimum=1)

    secret_str = os.getenv("SENSES_TOKEN_SECRET", "").strip()
    if secret_str:
        token_secret = secret_str.encode("utf-8")
    elif env == "production":
        raise RuntimeError(
            "SENSES_TOKEN_SECRET must be set when SENSES_ENV=production. "
            "Generate one with: python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    else:
        token_secret = secrets.token_bytes(32)
        logger.warning(
            "SENSES_TOKEN_SECRET is not set; using an ephemeral per-process secret for local development. "
            "Tokens will become invalid if the server restarts."
        )

    origins_raw = os.getenv("SENSES_ALLOWED_ORIGINS", "*").strip()
    allowed_origins = [origin.strip() for origin in origins_raw.split(",") if origin.strip()] or ["*"]

    return Settings(
        env=env,
        host=host,
        port=port,
        token_secret=token_secret,
        bootstrap_key=os.getenv("SENSES_BOOTSTRAP_KEY", "").strip(),
        access_token_ttl_seconds=_get_int("SENSES_ACCESS_TOKEN_TTL_SECONDS", 900, minimum=30),
        refresh_token_ttl_seconds=_get_int("SENSES_REFRESH_TOKEN_TTL_SECONDS", 86400, minimum=60),
        pairing_code_ttl_seconds=_get_int("SENSES_PAIRING_CODE_TTL_SECONDS", 300, minimum=30),
        max_message_bytes=_get_int("SENSES_MAX_MESSAGE_BYTES", 4096, minimum=256),
        max_text_length=_get_int("SENSES_MAX_TEXT_LENGTH", 1000, minimum=1),
        ack_timeout_seconds=_get_int("SENSES_ACK_TIMEOUT_SECONDS", 15, minimum=1),
        auth_timeout_seconds=_get_int("SENSES_AUTH_TIMEOUT_SECONDS", 10, minimum=1),
        allowed_origins=allowed_origins,
    )
