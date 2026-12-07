"""Pydantic schemas for REST pairing/auth and WebSocket message validation."""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PairStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    laptop_id: str = Field(..., min_length=8, max_length=128)
    device_name: str = Field(default="Laptop Agent", min_length=1, max_length=64)
    bootstrap_key: Optional[str] = Field(default=None, max_length=256)


class PairStartResponse(BaseModel):
    pair_id: str
    laptop_id: str
    pairing_code: str
    pairing_expires_at: int
    access_token: str
    refresh_token: str
    token_expires_at: int


class PairClaimRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pairing_code: str = Field(..., min_length=4, max_length=16)
    mobile_id: str = Field(..., min_length=8, max_length=128)
    device_name: str = Field(default="Mobile App", min_length=1, max_length=64)

    @field_validator("pairing_code")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper().replace("-", "").replace(" ", "")


class PairClaimResponse(BaseModel):
    pair_id: str
    laptop_id: str
    laptop_name: str
    mobile_id: str
    access_token: str
    refresh_token: str
    token_expires_at: int


class RefreshTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str = Field(..., min_length=16, max_length=256)


class RefreshTokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_expires_at: int


class AuthFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["auth"]
    token: str = Field(..., min_length=16, max_length=2048)


class MobileTextFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["message"]
    message_id: str = Field(..., min_length=4, max_length=64)
    text: str = Field(..., min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def reject_blank_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Message text cannot be empty or whitespace only.")
        return stripped


class AgentAckFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ack"]
    message_id: str = Field(..., min_length=4, max_length=64)
    status: Literal["received"]
    detail: str = Field(..., min_length=1, max_length=500)
    timestamp: str = Field(..., min_length=1, max_length=64)


class PingFrame(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["ping"]
