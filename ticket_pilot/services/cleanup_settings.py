"""Validate the deployment's cleanup options without accepting or persisting credentials."""

from dataclasses import replace
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.orm import Session

from ticket_pilot.config import Settings
from ticket_pilot.models import CleanupSettings
from ticket_pilot.services.ai_cleanup import AiCleanupError, _validate_private_network_provider_base_url

ModelName = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\s\x00-\x1f]+$")]
Endpoint = Annotated[str, Field(min_length=1, max_length=512)]


class CleanupOptions(BaseModel):
    """Allow only cleanup-specific overrides, including a separate Gemini base for cleanup."""

    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid", allow_inf_nan=False)
    ai_cleanup_enabled: bool = False
    ai_cleanup_provider: Literal["gemini", "grok", "ollama", "lm_studio"]
    ai_cleanup_timeout_seconds: float = Field(gt=0, le=300)
    ai_cleanup_max_input_chars: int = Field(gt=0, le=32000)
    ai_cleanup_revert_retention_hours: float = Field(gt=0, le=8760)
    ai_cleanup_instructions: str = Field(min_length=1, max_length=16000)
    gemini_cleanup_model: ModelName
    gemini_api_base: Endpoint
    groq_cleanup_model: ModelName
    groq_cleanup_api_base_url: Endpoint
    ollama_cleanup_model: ModelName
    ollama_cleanup_api_base_url: Endpoint
    lm_studio_cleanup_model: ModelName
    lm_studio_cleanup_api_base_url: Endpoint

    @field_validator("gemini_api_base", "groq_cleanup_api_base_url", "ollama_cleanup_api_base_url", "lm_studio_cleanup_api_base_url")
    @classmethod
    def validate_endpoint(cls, value: str, info) -> str:
        """Prevent sending server keys to arbitrary origins or embedding credentials in URLs."""
        url = urlsplit(value)
        if url.username is not None or url.query or url.fragment or "\\" in value or any(c.isspace() for c in value):
            raise ValueError("Invalid endpoint")
        cloud = {"gemini_api_base": "generativelanguage.googleapis.com", "groq_cleanup_api_base_url": "api.groq.com"}
        if info.field_name in cloud:
            if url.scheme != "https" or url.netloc != cloud[info.field_name]:
                raise ValueError("Expected the provider HTTPS origin")
        else:
            if url.port == 0:
                raise ValueError("Invalid port")
            try:
                _validate_private_network_provider_base_url("Local", value)
            except AiCleanupError as exc:
                raise ValueError("Private network required") from exc
        return value.rstrip("/")


def cleanup_settings(session: Session, defaults: Settings) -> Settings:
    """Apply validated overrides to a request-local copy only. Fail closed on corrupt data."""
    row = session.get(CleanupSettings, 1)
    if row is None:
        return defaults
    try:
        options = CleanupOptions.model_validate(row.options)
    except ValidationError:
        return replace(defaults, ai_cleanup_enabled=False)
    return replace(defaults, **options.model_dump())
