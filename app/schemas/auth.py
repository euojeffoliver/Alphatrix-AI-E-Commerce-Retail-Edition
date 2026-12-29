"""Schemas Pydantic de autenticacao, cadastro e sessao."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.password_policy import validate_password


class UserRegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(..., min_length=2, max_length=150)
    # WhatsApp que recebe os codigos de acesso
    phone: str = Field(..., min_length=10, max_length=32)
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, max_length=64)
    postal_code: str | None = Field(default=None, max_length=20)

    @field_validator("email")
    @classmethod
    def validate_email_format(cls, value: str) -> str:
        normalized = value.strip().lower()
        if "@" not in normalized or "." not in normalized.split("@")[-1]:
            raise ValueError("Informe um e-mail válido.")
        return normalized

    @field_validator("password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        return validate_password(value)

    @field_validator("full_name")
    @classmethod
    def strip_full_name(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned) < 2:
            raise ValueError("O nome precisa ter ao menos 2 letras.")
        return cleaned

    @model_validator(mode="after")
    def refuse_personal_password(self) -> "UserRegisterRequest":
        validate_password(self.password, email=self.email, full_name=self.full_name)
        return self


class AdminSetupRequest(UserRegisterRequest):
    """Cria o primeiro administrador. So vale enquanto nao existe nenhum."""

    # A conta do ADM nao recebe codigo por WhatsApp
    phone: str | None = Field(default=None, max_length=32)  # type: ignore[assignment]
    setup_code: str | None = Field(default=None, max_length=128)


class UserLoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)
    totp_code: str | None = Field(default=None, max_length=24)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower()


class NewPasswordRequest(BaseModel):
    """Senha nova depois de provar quem e: codigo do ADM ou codigo do WhatsApp mais 2FA."""

    token: str = Field(..., min_length=16, max_length=2048)
    new_password: str = Field(..., min_length=8, max_length=128)


class ForgotStartRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)


class ForgotCodeRequest(BaseModel):
    token: str = Field(..., min_length=16, max_length=2048)
    code: str = Field(..., min_length=6, max_length=24)


class ForgotStepResponse(BaseModel):
    """No primeiro passo e sempre igual, exista a conta ou nao."""

    token: str
    message: str
    resend_after: int = 60
    # So quem usa o aplicativo autenticador passa por mais uma etapa
    needs_2fa: bool = True


class TwoFactorVerifyRequest(BaseModel):
    challenge_token: str = Field(..., min_length=16, max_length=1024)
    code: str = Field(..., min_length=6, max_length=24)


class SignInCodeResendRequest(BaseModel):
    """Outro codigo de entrada. `phone` corrige o numero digitado errado no cadastro."""

    challenge_token: str = Field(..., min_length=16, max_length=1024)
    phone: str | None = Field(default=None, min_length=10, max_length=32)


class TwoFactorRotateRequest(BaseModel):
    """Troca do 2FA, confirmada com um codigo do aplicativo atual."""

    current_code: str = Field(..., min_length=6, max_length=24)


class UserPublicResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    email: str
    full_name: str
    role: str
    is_active: bool
    totp_verified: bool = False
    created_at: datetime


class AuthSessionResponse(BaseModel):
    user: UserPublicResponse
    access_token: str | None = None
    token_type: str = "bearer"
    requires_2fa: bool = False
    enrollment_required: bool = False
    challenge_token: str | None = None
    # Onde esta o codigo: app (autenticador), whatsapp ou email
    second_factor: str = "app"
    code_sent_to: str | None = None
    resend_after: int = 0
    can_correct_phone: bool = False
    totp_qr_data_uri: str | None = None
    totp_manual_secret: str | None = None
    otpauth_uri: str | None = None
    recovery_codes: list[str] | None = None
    # A loja redefiniu o acesso: falta criar a senha nova
    new_password_token: str | None = None
    # Conta sem WhatsApp confirmado: a tela pede depois do 2FA
    phone_required: bool = False
    phone_hint: str | None = None
    message: str


class LogoutResponse(BaseModel):
    message: str
