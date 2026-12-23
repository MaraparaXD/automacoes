"""Configurações lidas do ambiente ou do arquivo .env."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "NOC Automation"
    app_env: str = "simulation"
    dry_run: bool = True

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_dir: Path = Path("logs")
    log_max_bytes: int = Field(5 * 1024 * 1024, ge=10_000)
    log_backup_count: int = Field(5, ge=1)

    check_interval_seconds: int = Field(60, ge=5)
    down_threshold_minutes: int = Field(15, ge=1)
    followup_threshold_hours: float = Field(5, gt=0)
    stale_data_minutes: int = Field(5, ge=1)
    recovery_stable_minutes: int = Field(2, ge=0)
    site_down_alert_minutes: int = Field(5, ge=0)

    correlation_min_hosts: int = Field(3, ge=2)
    correlation_window_minutes: int = Field(10, ge=1)

    validation_retry_minutes: int = Field(5, ge=1)
    validation_max_attempts: int = Field(3, ge=1)
    contact_retry_minutes: int = Field(5, ge=1)
    contact_max_attempts: int = Field(3, ge=1)
    # Prazo para a Meta confirmar a entrega; depois disso a mensagem vai para análise humana
    # e NUNCA é reenviada automaticamente.
    delivery_confirmation_minutes: int = Field(30, ge=1)
    # Alertas internos: tentativas antes de desistir e encaminhar para revisão humana.
    alert_max_attempts: int = Field(3, ge=1)
    ind_retry_minutes: int = Field(2, ge=1)
    ind_max_attempts: int = Field(5, ge=1)

    database_url: str = "sqlite:///data/noc_automation.db"
    simulation_dir: Path = Path("data/simulation")
    lock_lease_seconds: int = Field(300, ge=30)

    timezone: str = "America/Sao_Paulo"
    company_name: str = "Empresa Fictícia"
    contact_tag: str = "Contato para o Zap"

    inventory_file: Path | None = None
    message_templates_file: Path | None = None

    checkmk_provider: str = "mock"
    ind_provider: str = "mock"
    whatsapp_provider: str = "mock"
    probe_provider: str = "mock"
    alert_provider: str = "mock"

    enable_real_notifications: bool = False
    enable_checkmk_writes: bool = False
    enable_ind_writes: bool = False

    @field_validator("inventory_file", "message_templates_file", mode="before")
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError(f"fuso horário desconhecido: {value}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @property
    def down_threshold(self) -> timedelta:
        return timedelta(minutes=self.down_threshold_minutes)

    @property
    def followup_threshold(self) -> timedelta:
        return timedelta(hours=self.followup_threshold_hours)

    @property
    def recovery_stable(self) -> timedelta:
        return timedelta(minutes=self.recovery_stable_minutes)
