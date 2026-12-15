"""Schemas Pydantic de autenticacao, cadastro e sessao."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UserRegisterRequest(BaseModel):
    """Payload to register a new customer account."""

    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(..., min_length=2, max_length=150)
    phone: str | None = Field(default=None, max_length=32)
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=64)
    postal_code: str | None = Field(default=None, max_length=20)

    @field_validator("email")
    @classmethod
    def validate_email_format(cls, value: str) -> str:
        normalized = value.strip().lower()
        if "@" not in normalized or "." not in normalized.split("@")[-1]:
            raise ValueError("Invalid email address")
        return normalized

    @field_validator("password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        weak_passwords = {"12345678", "123456789", "password", "password123", "qwerty123", "admin123"}
        if value.strip().lower() in weak_passwords:
            raise ValueError("Password is too common; choose a stronger password")
        has_letter = any(ch.isalpha() for ch in value)
        has_digit = any(ch.isdigit() for ch in value)
        if not (has_letter and has_digit):
            raise ValueError("Password must contain at least one letter and one number")
        return value

    @field_validator("full_name")
    @classmethod
    def strip_full_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("Full name must have at least 2 characters")
        return cleaned


class AdminSetupRequest(UserRegisterRequest):
    """Payload for first-time administrator setup when zero admins exist."""


class UserLoginRequest(BaseModel):
    """Credentials payload for user or administrator login."""

    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)
    totp_code: str | None = Field(default=None, max_length=24)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class TwoFactorVerifyRequest(BaseModel):
    """Payload to complete the second authentication factor step."""

    challenge_token: str = Field(..., min_length=16, max_length=1024)
    code: str = Field(..., min_length=6, max_length=24)


class TwoFactorRotateRequest(BaseModel):
    """Payload to rotate TOTP secret using a valid active second-factor code."""

    current_code: str = Field(..., min_length=6, max_length=24)


class UserPublicResponse(BaseModel):
    """Safe user representation excluding password_hash."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    totp_verified: bool = False
    created_at: datetime


class AuthSessionResponse(BaseModel):
    """Response returned upon login, registration, or 2FA verification."""

    user: UserPublicResponse
    access_token: str | None = None
    token_type: str = "bearer"
    requires_2fa: bool = False
    enrollment_required: bool = False
    challenge_token: str | None = None
    totp_qr_data_uri: str | None = None
    totp_manual_secret: str | None = None
    otpauth_uri: str | None = None
    recovery_codes: list[str] | None = None
    message: str


class LogoutResponse(BaseModel):
    """Response returned when clearing a session cookie."""

    message: str
