"""In-memory pairing, refresh token, and WebSocket connection/routing store."""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import WebSocket

from app.config import Settings
from app.schemas import AgentAckFrame
from app.security import (
    DeviceRole,
    TokenClaims,
    create_access_token,
    generate_pairing_code,
    generate_refresh_token,
    hash_token,
)

logger = logging.getLogger("senses.store")


class PairingError(Exception):
    """Raised when pairing creation or claim fails."""

    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class AuthError(Exception):
    """Raised when token refresh or authorization fails."""

    def __init__(self, code: str, message: str, status_code: int = 401) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass
class PairingRecord:
    pair_id: str
    laptop_id: str
    laptop_name: str
    mobile_ids: Set[str] = field(default_factory=set)
    created_at: int = field(default_factory=lambda: int(time.time()))


@dataclass
class PairingCodeRecord:
    code: str
    pair_id: str
    laptop_id: str
    expires_at: int
    used: bool = False


@dataclass
class RefreshTokenRecord:
    token_hash: str
    device_id: str
    role: DeviceRole
    pair_id: str
    laptop_id: str
    expires_at: int
    revoked: bool = False


@dataclass
class PendingAck:
    message_id: str
    mobile_id: str
    laptop_id: str
    timeout_task: asyncio.Task[None]


class RelayStore:
    """Thread/task-safe in-memory state for paired devices and active WebSockets."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._lock = asyncio.Lock()
        self._pairings_by_id: Dict[str, PairingRecord] = {}
        self._pair_id_by_laptop: Dict[str, str] = {}
        self._pairing_codes: Dict[str, PairingCodeRecord] = {}
        self._refresh_tokens: Dict[str, RefreshTokenRecord] = {}
        self._active_agents: Dict[str, WebSocket] = {}
        self._active_mobiles: Dict[str, WebSocket] = {}
        self._pending_acks: Dict[str, PendingAck] = {}

    def _issue_credentials(
        self,
        *,
        device_id: str,
        role: DeviceRole,
        pair_id: str,
        laptop_id: str,
    ) -> Tuple[str, str, int]:
        access_token, token_expires_at = create_access_token(
            secret=self._settings.token_secret,
            device_id=device_id,
            role=role,
            pair_id=pair_id,
            laptop_id=laptop_id,
            ttl_seconds=self._settings.access_token_ttl_seconds,
        )
        raw_refresh = generate_refresh_token()
        refresh_hash = hash_token(raw_refresh)
        self._refresh_tokens[refresh_hash] = RefreshTokenRecord(
            token_hash=refresh_hash,
            device_id=device_id,
            role=role,
            pair_id=pair_id,
            laptop_id=laptop_id,
            expires_at=int(time.time()) + self._settings.refresh_token_ttl_seconds,
        )
        return access_token, raw_refresh, token_expires_at

    def _prune_expired_codes(self, now: int) -> None:
        expired = [code for code, rec in self._pairing_codes.items() if rec.expires_at <= now or rec.used]
        for code in expired:
            self._pairing_codes.pop(code, None)

    async def start_pairing(
        self, *, laptop_id: str, device_name: str
    ) -> Tuple[str, str, int, str, str, int]:
        """Register or reuse a laptop pairing record and issue a single-use pairing code."""
        now = int(time.time())
        async with self._lock:
            self._prune_expired_codes(now)
            pair_id = self._pair_id_by_laptop.get(laptop_id)
            if pair_id and pair_id in self._pairings_by_id:
                pairing = self._pairings_by_id[pair_id]
                pairing.laptop_name = device_name
            else:
                pair_id = f"pair_{secrets.token_hex(8)}"
                pairing = PairingRecord(pair_id=pair_id, laptop_id=laptop_id, laptop_name=device_name)
                self._pairings_by_id[pair_id] = pairing
                self._pair_id_by_laptop[laptop_id] = pair_id

            code = generate_pairing_code()
            while code in self._pairing_codes:
                code = generate_pairing_code()

            pairing_expires_at = now + self._settings.pairing_code_ttl_seconds
            self._pairing_codes[code] = PairingCodeRecord(
                code=code,
                pair_id=pair_id,
                laptop_id=laptop_id,
                expires_at=pairing_expires_at,
            )

            access_token, refresh_token, token_expires_at = self._issue_credentials(
                device_id=laptop_id,
                role="laptop",
                pair_id=pair_id,
                laptop_id=laptop_id,
            )

        return pair_id, code, pairing_expires_at, access_token, refresh_token, token_expires_at

    async def claim_pairing_code(
        self, *, pairing_code: str, mobile_id: str, device_name: str
    ) -> Tuple[PairingRecord, str, str, int]:
        """Atomically consume a single-use pairing code and issue mobile credentials."""
        now = int(time.time())
        async with self._lock:
            record = self._pairing_codes.get(pairing_code)
            if record is None or record.used:
                raise PairingError("INVALID_PAIRING_CODE", "Invalid or already used pairing code.", 400)

            if record.expires_at <= now:
                record.used = True
                self._pairing_codes.pop(pairing_code, None)
                raise PairingError(
                    "PAIRING_CODE_EXPIRED",
                    "Pairing code has expired. Generate a new one on the laptop agent.",
                    410,
                )

            pairing = self._pairings_by_id.get(record.pair_id)
            if pairing is None:
                raise PairingError("PAIRING_NOT_FOUND", "Target laptop pairing no longer exists.", 404)

            # Enforce single-use before issuing credentials.
            record.used = True
            self._pairing_codes.pop(pairing_code, None)
            pairing.mobile_ids.add(mobile_id)

            access_token, refresh_token, token_expires_at = self._issue_credentials(
                device_id=mobile_id,
                role="mobile",
                pair_id=pairing.pair_id,
                laptop_id=pairing.laptop_id,
            )
            logger.info("Paired mobile=%s (%s) with laptop=%s", mobile_id, device_name, pairing.laptop_id)
            return pairing, access_token, refresh_token, token_expires_at

    async def rotate_refresh_token(self, raw_refresh_token: str) -> Tuple[str, str, int]:
        """Validate and rotate a refresh token, issuing fresh short-lived credentials."""
        now = int(time.time())
        token_hash = hash_token(raw_refresh_token)
        async with self._lock:
            record = self._refresh_tokens.get(token_hash)
            if record is None or record.revoked:
                raise AuthError("INVALID_REFRESH_TOKEN", "Refresh token is invalid or revoked.")
            if record.expires_at <= now:
                record.revoked = True
                raise AuthError("REFRESH_TOKEN_EXPIRED", "Refresh token has expired; please re-pair.")

            pairing = self._pairings_by_id.get(record.pair_id)
            if pairing is None:
                raise AuthError("PAIRING_NOT_FOUND", "Device pairing no longer exists.")

            if record.role == "laptop" and pairing.laptop_id != record.device_id:
                raise AuthError("DEVICE_NOT_AUTHORIZED", "Laptop identity mismatch.")
            if record.role == "mobile" and record.device_id not in pairing.mobile_ids:
                raise AuthError("DEVICE_NOT_AUTHORIZED", "Mobile device is not paired.")

            # Rotate single-use refresh token.
            record.revoked = True
            self._refresh_tokens.pop(token_hash, None)
            return self._issue_credentials(
                device_id=record.device_id,
                role=record.role,
                pair_id=record.pair_id,
                laptop_id=record.laptop_id,
            )

    async def _safe_send(self, ws: WebSocket, payload: Dict[str, Any]) -> bool:
        try:
            await ws.send_json(payload)
            return True
        except Exception:
            return False

    async def register_agent(self, claims: TokenClaims, ws: WebSocket) -> None:
        """Register an authenticated laptop WebSocket and notify paired mobile clients."""
        mobile_sockets: List[WebSocket] = []
        old_ws: Optional[WebSocket] = None
        laptop_name = "Laptop Agent"

        async with self._lock:
            pairing = self._pairings_by_id.get(claims.pair_id)
            if pairing is None or pairing.laptop_id != claims.device_id:
                raise AuthError("PAIRING_NOT_FOUND", "Laptop pairing does not exist on server.")

            laptop_name = pairing.laptop_name
            old_ws = self._active_agents.get(claims.laptop_id)
            self._active_agents[claims.laptop_id] = ws
            for mobile_id in pairing.mobile_ids:
                m_ws = self._active_mobiles.get(mobile_id)
                if m_ws is not None:
                    mobile_sockets.append(m_ws)

        if old_ws is not None and old_ws is not ws:
            try:
                await old_ws.close(code=4001, reason="Replaced by new laptop connection")
            except Exception:
                pass

        status_payload = {
            "type": "laptop_status",
            "online": True,
            "laptop_id": claims.laptop_id,
            "laptop_name": laptop_name,
        }
        for m_ws in mobile_sockets:
            await self._safe_send(m_ws, status_payload)

    async def unregister_agent(self, laptop_id: str, ws: WebSocket) -> None:
        """Remove laptop WebSocket if current, fail pending acks, and notify mobile clients."""
        mobile_sockets: List[WebSocket] = []
        failed_pending: List[PendingAck] = []
        laptop_name = "Laptop Agent"

        async with self._lock:
            if self._active_agents.get(laptop_id) is not ws:
                return
            self._active_agents.pop(laptop_id, None)

            pair_id = self._pair_id_by_laptop.get(laptop_id)
            pairing = self._pairings_by_id.get(pair_id) if pair_id else None
            if pairing:
                laptop_name = pairing.laptop_name
                for mobile_id in pairing.mobile_ids:
                    m_ws = self._active_mobiles.get(mobile_id)
                    if m_ws is not None:
                        mobile_sockets.append(m_ws)

            for msg_id in [k for k, v in self._pending_acks.items() if v.laptop_id == laptop_id]:
                failed_pending.append(self._pending_acks.pop(msg_id))

        for pending in failed_pending:
            pending.timeout_task.cancel()
            m_ws = self._active_mobiles.get(pending.mobile_id)
            if m_ws is not None:
                await self._safe_send(
                    m_ws,
                    {
                        "type": "error",
                        "code": "LAPTOP_DISCONNECTED",
                        "message_id": pending.message_id,
                        "message": "Laptop disconnected before acknowledging the message.",
                    },
                )

        status_payload = {
            "type": "laptop_status",
            "online": False,
            "laptop_id": laptop_id,
            "laptop_name": laptop_name,
        }
        for m_ws in mobile_sockets:
            await self._safe_send(m_ws, status_payload)

    async def register_mobile(self, claims: TokenClaims, ws: WebSocket) -> Dict[str, Any]:
        """Register an authenticated mobile WebSocket and return initial laptop status."""
        old_ws: Optional[WebSocket] = None
        async with self._lock:
            pairing = self._pairings_by_id.get(claims.pair_id)
            if pairing is None or claims.device_id not in pairing.mobile_ids:
                raise AuthError("DEVICE_NOT_PAIRED", "Mobile device is not paired with this laptop.")

            old_ws = self._active_mobiles.get(claims.device_id)
            self._active_mobiles[claims.device_id] = ws
            laptop_online = claims.laptop_id in self._active_agents
            laptop_name = pairing.laptop_name

        if old_ws is not None and old_ws is not ws:
            try:
                await old_ws.close(code=4001, reason="Replaced by new mobile connection")
            except Exception:
                pass

        return {
            "type": "laptop_status",
            "online": laptop_online,
            "laptop_id": claims.laptop_id,
            "laptop_name": laptop_name,
        }

    async def unregister_mobile(self, mobile_id: str, ws: WebSocket) -> None:
        async with self._lock:
            if self._active_mobiles.get(mobile_id) is ws:
                self._active_mobiles.pop(mobile_id, None)

    async def _watch_ack_timeout(self, message_id: str) -> None:
        try:
            await asyncio.sleep(self._settings.ack_timeout_seconds)
            async with self._lock:
                pending = self._pending_acks.pop(message_id, None)
                m_ws = self._active_mobiles.get(pending.mobile_id) if pending else None

            if pending and m_ws is not None:
                await self._safe_send(
                    m_ws,
                    {
                        "type": "error",
                        "code": "ACK_TIMEOUT",
                        "message_id": message_id,
                        "message": f"Laptop did not acknowledge within {self._settings.ack_timeout_seconds}s.",
                    },
                )
        except asyncio.CancelledError:
            return

    async def route_mobile_message(
        self, *, claims: TokenClaims, mobile_ws: WebSocket, message_id: str, text: str
    ) -> None:
        """Route a validated text message from an authenticated mobile client to its paired laptop."""
        async with self._lock:
            pairing = self._pairings_by_id.get(claims.pair_id)
            if pairing is None or claims.device_id not in pairing.mobile_ids:
                await self._safe_send(
                    mobile_ws,
                    {
                        "type": "error",
                        "code": "NOT_PAIRED",
                        "message_id": message_id,
                        "message": "Mobile device is not paired with this laptop.",
                    },
                )
                return

            if message_id in self._pending_acks:
                await self._safe_send(
                    mobile_ws,
                    {
                        "type": "error",
                        "code": "DUPLICATE_MESSAGE_ID",
                        "message_id": message_id,
                        "message": "Duplicate message_id is already awaiting acknowledgment.",
                    },
                )
                return

            laptop_ws = self._active_agents.get(claims.laptop_id)
            if laptop_ws is None:
                await self._safe_send(
                    mobile_ws,
                    {
                        "type": "error",
                        "code": "LAPTOP_UNAVAILABLE",
                        "message_id": message_id,
                        "message": "Laptop agent is offline. Start the laptop agent and wait for it to connect.",
                    },
                )
                return

            timeout_task = asyncio.create_task(self._watch_ack_timeout(message_id))
            self._pending_acks[message_id] = PendingAck(
                message_id=message_id,
                mobile_id=claims.device_id,
                laptop_id=claims.laptop_id,
                timeout_task=timeout_task,
            )

        forwarded = await self._safe_send(
            laptop_ws,
            {
                "type": "message",
                "message_id": message_id,
                "mobile_id": claims.device_id,
                "text": text,
                "sent_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        if not forwarded:
            async with self._lock:
                pending = self._pending_acks.pop(message_id, None)
            if pending:
                pending.timeout_task.cancel()
            await self._safe_send(
                mobile_ws,
                {
                    "type": "error",
                    "code": "DELIVERY_FAILED",
                    "message_id": message_id,
                    "message": "Failed to send message to laptop connection.",
                },
            )

    async def route_laptop_ack(self, *, claims: TokenClaims, laptop_ws: WebSocket, ack: AgentAckFrame) -> None:
        """Route a laptop agent acknowledgment back to the originating mobile client."""
        async with self._lock:
            pending = self._pending_acks.get(ack.message_id)
            if pending is None:
                await self._safe_send(
                    laptop_ws,
                    {
                        "type": "error",
                        "code": "UNKNOWN_MESSAGE_ID",
                        "message_id": ack.message_id,
                        "message": "No pending message found for this acknowledgment (it may have timed out).",
                    },
                )
                return

            if pending.laptop_id != claims.device_id:
                await self._safe_send(
                    laptop_ws,
                    {
                        "type": "error",
                        "code": "FORBIDDEN_ACK",
                        "message_id": ack.message_id,
                        "message": "Not authorized to acknowledge this message.",
                    },
                )
                return

            self._pending_acks.pop(ack.message_id, None)
            mobile_ws = self._active_mobiles.get(pending.mobile_id)

        pending.timeout_task.cancel()
        if mobile_ws is None:
            logger.info("Mobile %s disconnected before receiving ack for %s", pending.mobile_id, ack.message_id)
            return

        await self._safe_send(
            mobile_ws,
            {
                "type": "ack",
                "message_id": ack.message_id,
                "status": ack.status,
                "detail": ack.detail,
                "timestamp": ack.timestamp,
                "laptop_id": claims.device_id,
            },
        )
