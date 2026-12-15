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

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class UserPublicResponse(BaseModel):
    """Safe user representation excluding password_hash."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime


class AuthSessionResponse(BaseModel):
    """Response returned upon successful login or registration."""

    user: UserPublicResponse
    access_token: str
    token_type: str = "bearer"
    message: str


class LogoutResponse(BaseModel):
    """Response returned when clearing a session cookie."""

    message: str
