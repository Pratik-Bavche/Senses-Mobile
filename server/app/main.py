"""FastAPI relay backend for the SENSES AI mobile-to-laptop prototype."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import ValidationError

from app.config import Settings, load_settings
from app.schemas import (
    AgentAckFrame,
    AuthFrame,
    MobileTextFrame,
    PairClaimRequest,
    PairClaimResponse,
    PairStartRequest,
    PairStartResponse,
    PingFrame,
    RefreshTokenRequest,
    RefreshTokenResponse,
)
from app.security import DeviceRole, TokenClaims, TokenValidationError, verify_access_token
from app.store import AuthError, PairingError, RelayStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("senses.main")

settings: Settings = load_settings()
store = RelayStore(settings)

app = FastAPI(
    title="SENSES AI Relay Backend",
    description="Connectivity prototype relay that forwards validated text messages and acknowledgments only.",
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    """Basic health check endpoint for cloud host readiness probes."""
    return {
        "status": "ok",
        "service": "senses-ai-relay",
        "mode": "text-acknowledgment-only",
        "max_message_bytes": settings.max_message_bytes,
        "max_text_length": settings.max_text_length,
    }


@app.post("/api/pair/start", response_model=PairStartResponse)
async def start_pairing(payload: PairStartRequest) -> PairStartResponse:
    """Register a laptop agent and generate a single-use, time-limited pairing code."""
    if settings.bootstrap_key:
        provided = (payload.bootstrap_key or "").encode("utf-8")
        expected = settings.bootstrap_key.encode("utf-8")
        if not hmac.compare_digest(provided, expected):
            raise HTTPException(status_code=403, detail="Invalid bootstrap key.")

    pair_id, code, pairing_expires_at, access_token, refresh_token, token_expires_at = (
        await store.start_pairing(laptop_id=payload.laptop_id, device_name=payload.device_name)
    )
    return PairStartResponse(
        pair_id=pair_id,
        laptop_id=payload.laptop_id,
        pairing_code=code,
        pairing_expires_at=pairing_expires_at,
        access_token=access_token,
        refresh_token=refresh_token,
        token_expires_at=token_expires_at,
    )


@app.post("/api/pair/claim", response_model=PairClaimResponse)
async def claim_pairing(payload: PairClaimRequest) -> PairClaimResponse:
    """Consume a single-use pairing code from a mobile client and issue short-lived tokens."""
    try:
        pairing, access_token, refresh_token, token_expires_at = await store.claim_pairing_code(
            pairing_code=payload.pairing_code,
            mobile_id=payload.mobile_id,
            device_name=payload.device_name,
        )
    except PairingError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc

    return PairClaimResponse(
        pair_id=pairing.pair_id,
        laptop_id=pairing.laptop_id,
        laptop_name=pairing.laptop_name,
        mobile_id=payload.mobile_id,
        access_token=access_token,
        refresh_token=refresh_token,
        token_expires_at=token_expires_at,
    )


@app.post("/api/auth/refresh", response_model=RefreshTokenResponse)
async def refresh_auth(payload: RefreshTokenRequest) -> RefreshTokenResponse:
    """Exchange a valid refresh token for a new short-lived access token and rotated refresh token."""
    try:
        access_token, refresh_token, token_expires_at = await store.rotate_refresh_token(payload.refresh_token)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc

    return RefreshTokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_expires_at=token_expires_at,
    )


async def _receive_validated_json(ws: WebSocket) -> Optional[Dict[str, Any]]:
    """Receive a WebSocket text frame, enforcing byte size limit and JSON object shape."""
    raw = await ws.receive_text()
    if len(raw.encode("utf-8")) > settings.max_message_bytes:
        await ws.send_json(
            {
                "type": "error",
                "code": "PAYLOAD_TOO_LARGE",
                "message": f"Payload exceeds {settings.max_message_bytes} byte limit.",
            }
        )
        return None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        await ws.send_json(
            {
                "type": "error",
                "code": "INVALID_JSON",
                "message": "Frame must be valid JSON.",
            }
        )
        return None

    if not isinstance(parsed, dict):
        await ws.send_json(
            {
                "type": "error",
                "code": "INVALID_PAYLOAD",
                "message": "JSON payload must be an object.",
            }
        )
        return None

    return parsed


async def _safe_send_and_close(ws: WebSocket, payload: Dict[str, Any], code: int, reason: str) -> None:
    try:
        await ws.send_json(payload)
    except Exception:
        pass
    try:
        await ws.close(code=code, reason=reason)
    except Exception:
        pass


async def _authenticate_ws(ws: WebSocket, expected_role: DeviceRole) -> Optional[TokenClaims]:
    """Wait for the initial auth frame within auth_timeout_seconds and validate the access token."""
    try:
        raw_payload = await asyncio.wait_for(
            _receive_validated_json(ws),
            timeout=settings.auth_timeout_seconds,
        )
    except WebSocketDisconnect:
        return None
    except asyncio.TimeoutError:
        await _safe_send_and_close(
            ws,
            {
                "type": "error",
                "code": "AUTH_TIMEOUT",
                "message": "Authentication frame not received in time.",
            },
            code=4008,
            reason="Authentication timeout",
        )
        return None

    if raw_payload is None:
        try:
            await ws.close(code=4003, reason="Invalid authentication frame")
        except Exception:
            pass
        return None

    try:
        auth_frame = AuthFrame.model_validate(raw_payload)
        claims = verify_access_token(
            auth_frame.token,
            secret=settings.token_secret,
            expected_role=expected_role,
        )
    except (ValidationError, TokenValidationError) as exc:
        await _safe_send_and_close(
            ws,
            {
                "type": "error",
                "code": "UNAUTHORIZED",
                "message": str(exc),
            },
            code=4003,
            reason="Unauthorized",
        )
        return None

    return claims


@app.websocket("/ws/agent")
async def agent_websocket(ws: WebSocket) -> None:
    """Outbound WebSocket endpoint for paired laptop agents."""
    await ws.accept()
    claims = await _authenticate_ws(ws, expected_role="laptop")
    if claims is None:
        return

    try:
        await store.register_agent(claims, ws)
    except AuthError as exc:
        await ws.send_json({"type": "error", "code": exc.code, "message": exc.message})
        await ws.close(code=4003, reason=exc.message)
        return

    await ws.send_json(
        {
            "type": "authenticated",
            "role": "laptop",
            "device_id": claims.device_id,
            "pair_id": claims.pair_id,
            "expires_at": claims.expires_at,
        }
    )
    logger.info("Laptop agent connected: laptop_id=%s", claims.laptop_id)

    try:
        while True:
            payload = await _receive_validated_json(ws)
            if payload is None:
                continue

            msg_type = payload.get("type")
            if msg_type == "ping":
                try:
                    PingFrame.model_validate(payload)
                    await ws.send_json({"type": "pong"})
                except ValidationError:
                    await ws.send_json({"type": "error", "code": "INVALID_PING", "message": "Invalid ping frame."})
                continue

            if msg_type == "ack":
                try:
                    ack = AgentAckFrame.model_validate(payload)
                except ValidationError as exc:
                    await ws.send_json(
                        {
                            "type": "error",
                            "code": "INVALID_ACK_SHAPE",
                            "message": f"Invalid ack payload: {exc.errors()[0]['msg']}",
                        }
                    )
                    continue
                await store.route_laptop_ack(claims=claims, laptop_ws=ws, ack=ack)
                continue

            await ws.send_json(
                {
                    "type": "error",
                    "code": "UNSUPPORTED_FRAME",
                    "message": "Laptop agent may only send 'ack' or 'ping' frames.",
                }
            )
    except WebSocketDisconnect:
        logger.info("Laptop agent disconnected: laptop_id=%s", claims.laptop_id)
    except Exception:
        logger.exception("Unexpected error in laptop WebSocket loop: laptop_id=%s", claims.laptop_id)
    finally:
        await store.unregister_agent(claims.laptop_id, ws)


@app.websocket("/ws/mobile")
async def mobile_websocket(ws: WebSocket) -> None:
    """WebSocket endpoint for authenticated mobile clients."""
    await ws.accept()
    claims = await _authenticate_ws(ws, expected_role="mobile")
    if claims is None:
        return

    try:
        initial_status = await store.register_mobile(claims, ws)
    except AuthError as exc:
        await ws.send_json({"type": "error", "code": exc.code, "message": exc.message})
        await ws.close(code=4003, reason=exc.message)
        return

    await ws.send_json(
        {
            "type": "authenticated",
            "role": "mobile",
            "device_id": claims.device_id,
            "pair_id": claims.pair_id,
            "laptop_id": claims.laptop_id,
            "expires_at": claims.expires_at,
        }
    )
    await ws.send_json(initial_status)
    logger.info("Mobile client connected: mobile_id=%s laptop_id=%s", claims.device_id, claims.laptop_id)

    try:
        while True:
            payload = await _receive_validated_json(ws)
            if payload is None:
                continue

            msg_type = payload.get("type")
            if msg_type == "ping":
                try:
                    PingFrame.model_validate(payload)
                    await ws.send_json({"type": "pong"})
                except ValidationError:
                    await ws.send_json({"type": "error", "code": "INVALID_PING", "message": "Invalid ping frame."})
                continue

            if msg_type == "message":
                try:
                    msg = MobileTextFrame.model_validate(payload)
                except ValidationError as exc:
                    await ws.send_json(
                        {
                            "type": "error",
                            "code": "INVALID_MESSAGE_SHAPE",
                            "message": f"Invalid message payload: {exc.errors()[0]['msg']}",
                        }
                    )
                    continue

                if len(msg.text) > settings.max_text_length:
                    await ws.send_json(
                        {
                            "type": "error",
                            "code": "TEXT_TOO_LONG",
                            "message_id": msg.message_id,
                            "message": f"Text exceeds maximum length of {settings.max_text_length} characters.",
                        }
                    )
                    continue

                await store.route_mobile_message(
                    claims=claims,
                    mobile_ws=ws,
                    message_id=msg.message_id,
                    text=msg.text,
                )
                continue

            await ws.send_json(
                {
                    "type": "error",
                    "code": "UNSUPPORTED_FRAME",
                    "message": "Mobile client may only send 'message' or 'ping' frames.",
                }
            )
    except WebSocketDisconnect:
        logger.info("Mobile client disconnected: mobile_id=%s", claims.device_id)
    except Exception:
        logger.exception("Unexpected error in mobile WebSocket loop: mobile_id=%s", claims.device_id)
    finally:
        await store.unregister_mobile(claims.device_id, ws)
