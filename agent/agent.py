"""SENSES AI outbound laptop agent (display and acknowledgment prototype only).

This agent intentionally performs NO shell execution, NO desktop automation,
and NO file or OS control. It only maintains an outbound WebSocket connection
to the relay backend, displays received text messages in the terminal, and
returns a simple acknowledgment frame.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import socket
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol, Tuple
from urllib.parse import urlparse, urlunparse

import httpx
import websockets
from dotenv import load_dotenv
from websockets.exceptions import ConnectionClosed

AGENT_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=AGENT_DIR / ".env", override=False)


@dataclass(frozen=True)
class AgentConfig:
    backend_http_url: str
    backend_ws_url: str
    allow_insecure_ws: bool
    device_id: str
    device_name: str
    bootstrap_key: Optional[str]
    reconnect_base_seconds: float
    reconnect_max_seconds: float


@dataclass
class AgentCredentials:
    pair_id: str
    access_token: str
    refresh_token: str
    token_expires_at: int
    pairing_code: Optional[str] = None
    pairing_expires_at: Optional[int] = None


def _get_or_create_device_id() -> str:
    env_id = os.getenv("SENSES_DEVICE_ID", "").strip()
    if env_id:
        return env_id

    id_file = AGENT_DIR / ".device_id"
    if id_file.exists():
        stored = id_file.read_text(encoding="utf-8").strip()
        if len(stored) >= 8:
            return stored

    generated = f"laptop-{uuid.uuid4()}"
    id_file.write_text(generated, encoding="utf-8")
    return generated


def _derive_urls(raw_url: str, allow_insecure: bool) -> Tuple[str, str]:
    parsed = urlparse(raw_url.strip().rstrip("/"))
    if parsed.scheme not in ("http", "https"):
        raise RuntimeError(
            f"SENSES_BACKEND_URL must start with http:// or https://, got {raw_url!r}."
        )
    if parsed.scheme == "http" and not allow_insecure:
        raise RuntimeError(
            "Refusing insecure http:// / ws:// connection when SENSES_ALLOW_INSECURE_WS is false. "
            "Use https:// (which maps to wss://) in production."
        )

    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    http_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    ws_url = urlunparse((ws_scheme, parsed.netloc, f"{parsed.path}/ws/agent", "", "", ""))
    return http_url, ws_url


def load_config() -> AgentConfig:
    raw_backend = os.getenv("SENSES_BACKEND_URL", "http://localhost:8000")
    allow_insecure = os.getenv("SENSES_ALLOW_INSECURE_WS", "false").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    http_url, ws_url = _derive_urls(raw_backend, allow_insecure)

    device_name = os.getenv("SENSES_DEVICE_NAME", "").strip() or socket.gethostname()
    bootstrap_key = os.getenv("SENSES_BOOTSTRAP_KEY", "").strip() or None
    base_delay = max(0.5, float(os.getenv("SENSES_RECONNECT_BASE_SECONDS", "1.0")))
    max_delay = max(base_delay, float(os.getenv("SENSES_RECONNECT_MAX_SECONDS", "30.0")))

    return AgentConfig(
        backend_http_url=http_url,
        backend_ws_url=ws_url,
        allow_insecure_ws=allow_insecure,
        device_id=_get_or_create_device_id(),
        device_name=device_name,
        bootstrap_key=bootstrap_key,
        reconnect_base_seconds=base_delay,
        reconnect_max_seconds=max_delay,
    )


def _format_local_time(epoch_seconds: int) -> str:
    return datetime.fromtimestamp(epoch_seconds).strftime("%H:%M:%S")


async def start_pairing(config: AgentConfig) -> AgentCredentials:
    """Register this laptop agent with the backend and fetch a single-use pairing code."""
    payload = {
        "laptop_id": config.device_id,
        "device_name": config.device_name,
    }
    if config.bootstrap_key:
        payload["bootstrap_key"] = config.bootstrap_key

    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(f"{config.backend_http_url}/api/pair/start", json=payload)
        response.raise_for_status()
        data = response.json()

    return AgentCredentials(
        pair_id=data["pair_id"],
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        token_expires_at=data["token_expires_at"],
        pairing_code=data["pairing_code"],
        pairing_expires_at=data["pairing_expires_at"],
    )


async def refresh_credentials(config: AgentConfig, creds: AgentCredentials) -> AgentCredentials:
    """Rotate the refresh token to obtain a new short-lived access token."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        response = await client.post(
            f"{config.backend_http_url}/api/auth/refresh",
            json={"refresh_token": creds.refresh_token},
        )
        response.raise_for_status()
        data = response.json()

    return AgentCredentials(
        pair_id=creds.pair_id,
        access_token=data["access_token"],
        refresh_token=data["refresh_token"],
        token_expires_at=data["token_expires_at"],
    )


def _print_pairing_banner(config: AgentConfig, creds: AgentCredentials) -> None:
    print("\n" + "=" * 60)
    print("SENSES AI Laptop Agent (Text & Acknowledgment Demo Only)")
    print("=" * 60)
    print(f"Device Name : {config.device_name}")
    print(f"Device ID   : {config.device_id}")
    print(f"Backend WS  : {config.backend_ws_url}")
    if creds.pairing_code and creds.pairing_expires_at:
        ttl = max(0, creds.pairing_expires_at - int(time.time()))
        print("-" * 60)
        print(f"PAIRING CODE (single-use): {creds.pairing_code}")
        print(f"Expires at  : {_format_local_time(creds.pairing_expires_at)} (~{ttl}s)")
        print("Enter this code in the SENSES AI mobile app to pair.")
    print("=" * 60 + "\n")


class _WsSender(Protocol):
    async def send(self, message: str) -> Any: ...


async def _heartbeat_loop(ws: _WsSender, interval_seconds: float = 25.0) -> None:
    while True:
        await asyncio.sleep(interval_seconds)
        await ws.send(json.dumps({"type": "ping"}))


async def run_session(config: AgentConfig, creds: AgentCredentials) -> bool:
    """Connect outbound to /ws/agent, authenticate, and process incoming text messages.

    Returns True if the session authenticated cleanly (so backoff can reset).
    """
    authenticated = False
    async with websockets.connect(config.backend_ws_url, max_size=16384) as ws:
        await ws.send(json.dumps({"type": "auth", "token": creds.access_token}))

        raw_auth_reply = await asyncio.wait_for(ws.recv(), timeout=10.0)
        auth_reply = json.loads(raw_auth_reply)
        if auth_reply.get("type") != "authenticated":
            raise RuntimeError(f"Authentication failed: {auth_reply.get('message', auth_reply)}")

        authenticated = True
        print(f"[{_format_local_time(int(time.time()))}] Connected & authenticated. Waiting for messages...")

        ping_task = asyncio.create_task(_heartbeat_loop(ws))
        try:
            async for raw_frame in ws:
                try:
                    frame = json.loads(raw_frame)
                except json.JSONDecodeError:
                    print("[WARN] Received invalid JSON frame from backend.")
                    continue

                frame_type = frame.get("type")
                if frame_type == "pong":
                    continue
                if frame_type == "error":
                    print(f"[ERROR] {frame.get('code', 'SERVER_ERROR')}: {frame.get('message', '')}")
                    continue
                if frame_type != "message":
                    print(f"[INFO] Ignored frame type: {frame_type!r}")
                    continue

                message_id = str(frame.get("message_id", ""))
                mobile_id = str(frame.get("mobile_id", "unknown"))
                text = str(frame.get("text", ""))
                now_iso = datetime.now(timezone.utc).isoformat()

                # Display only — never execute commands or touch local OS/desktop.
                print(f"\n[{_format_local_time(int(time.time()))}] Message received")
                print(f"  From   : {mobile_id}")
                print(f"  ID     : {message_id}")
                print(f"  Text   : {text}")

                preview = text if len(text) <= 48 else f"{text[:45]}..."
                ack_payload = {
                    "type": "ack",
                    "message_id": message_id,
                    "status": "received",
                    "detail": f"Received by {config.device_name}: \"{preview}\"",
                    "timestamp": now_iso,
                }
                await ws.send(json.dumps(ack_payload))
                print(f"  Status : Sent acknowledgment ({message_id})\n")
        finally:
            ping_task.cancel()

    return authenticated


async def main() -> None:
    config = load_config()
    creds: Optional[AgentCredentials] = None
    attempt = 0

    while True:
        try:
            if creds is None:
                creds = await start_pairing(config)
                _print_pairing_banner(config, creds)
            elif creds.token_expires_at - int(time.time()) < 60:
                try:
                    creds = await refresh_credentials(config, creds)
                except httpx.HTTPStatusError:
                    print("[INFO] Refresh token rejected; requesting new pairing registration...")
                    creds = await start_pairing(config)
                    _print_pairing_banner(config, creds)

            session_ok = await run_session(config, creds)
            if session_ok:
                attempt = 0
        except ConnectionClosed as exc:
            print(f"[DISCONNECTED] WebSocket closed (code={exc.code}, reason={exc.reason or 'none'}).")
            if exc.code == 4003 and creds is not None:
                try:
                    creds = await refresh_credentials(config, creds)
                    print("[INFO] Refreshed short-lived access token.")
                except Exception:
                    creds = None
            elif exc.code == 4001:
                print("[INFO] Connection replaced by new session; retaining credentials.")
        except httpx.HTTPError as exc:
            print(f"[ERROR] Backend HTTP request failed: {exc}")
        except Exception as exc:
            print(f"[ERROR] Connection failure: {exc}")

        delay = min(
            config.reconnect_max_seconds,
            config.reconnect_base_seconds * (2 ** attempt),
        )
        jitter = random.uniform(0.0, min(1.0, delay * 0.25))
        wait_seconds = round(delay + jitter, 2)
        attempt = min(attempt + 1, 10)
        print(f"[RECONNECT] Retrying in {wait_seconds}s...")
        await asyncio.sleep(wait_seconds)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[EXIT] Laptop agent stopped.")
        sys.exit(0)
