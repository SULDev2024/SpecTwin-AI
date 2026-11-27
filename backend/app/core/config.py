from pathlib import Path
from typing import Literal

from app.schemas.compact import CompactLimits
from app.schemas.documents import ParsingSettings
from app.schemas.intelligence import IntelligenceSettings
from app.storage.provider_diagnostics import DiagnosticLimits
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", extra="ignore", hide_input_in_errors=True, env_nested_delimiter="__"
    )
    gemini_api_key: SecretStr = Field(default=SecretStr(""), exclude=True, repr=False)
    gemini_model: Literal["gemini-2.5-flash", "gemini-4-hydrogen"] = "gemini-2.5-flash"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    document_storage_root: Path = Field(
        default=ROOT / "data" / "documents", exclude=True, repr=False
    )
    document_limits: ParsingSettings = Field(default_factory=ParsingSettings)
    intelligence_storage_root: Path = Field(
        default=ROOT / "data" / "intelligence", exclude=True, repr=False
    )
    intelligence_fixture_root: Path = Field(
        default=ROOT / "data" / "fixtures" / "intelligence", exclude=True, repr=False
    )
    intelligence_limits: IntelligenceSettings = Field(default_factory=IntelligenceSettings)
    compact_limits: CompactLimits = Field(default_factory=CompactLimits)
    evidence_live_enabled: bool = False
    website_live_enabled: bool = False
    website_submission_discovery: bool = False
    provider_diagnostics_limits: DiagnosticLimits = Field(default_factory=DiagnosticLimits)
