"""Konfigurasi aplikasi: semua nilai dibaca dari environment variable (atau file .env)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

DRIVER = "postgresql+psycopg"


class Settings(BaseSettings):
    """Konfigurasi aplikasi.

    Nama field sama dengan nama environment variable (tidak peka huruf besar/kecil),
    misalnya `database_url` dibaca dari `DATABASE_URL`. Nilai environment variable
    menang atas nilai di file `.env`.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Variable lingkungan lain (misalnya dari platform/container) tidak mengganggu startup,
        # dan nilai kosong dianggap sama dengan tidak diisi.
        extra="ignore",
        env_ignore_empty=True,
    )

    # --- Wajib ---
    # Disimpan sebagai SecretStr agar nilainya tidak ikut tercetak lewat repr/log.
    database_url: SecretStr
    admin_username: str = Field(min_length=1)
    admin_password: SecretStr = Field(min_length=1)
    # Dipakai untuk menandatangani cookie sesi; harus panjang dan acak.
    secret_key: SecretStr = Field(min_length=32)

    # --- Aplikasi ---
    site_name: str = Field(default="Uptime Monitor", min_length=1, max_length=100)
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    session_ttl_hours: int = Field(default=12, ge=1)
    # true bila aplikasi hanya diakses lewat HTTPS (lihat README tentang reverse proxy).
    session_cookie_secure: bool = False
    # Batas jumlah target menjaga jumlah label metrics tetap kecil.
    max_targets: int = Field(default=20, ge=1, le=200)

    # --- Worker ---
    # Alamat internal (localhost, IP privat, dsb.) ditolak kecuali nilai ini true.
    allow_private_networks: bool = False
    check_concurrency: int = Field(default=5, ge=1, le=50)
    # Hasil cek lebih tua dari ini dihapus oleh worker; 0 = tidak pernah dihapus.
    retention_days: int = Field(default=30, ge=0)

    # --- Notifikasi (opsional): isi channel yang dipakai, satu atau keduanya ---
    notify_telegram_bot_token: SecretStr | None = None
    notify_telegram_chat_id: str | None = None
    notify_discord_webhook_url: SecretStr | None = None

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, value: SecretStr) -> SecretStr:
        """Terima juga format `postgres://` / `postgresql://` dari penyedia database."""
        url = make_url(value.get_secret_value())
        if url.drivername in {"postgres", "postgresql"}:
            url = url.set(drivername=DRIVER)
        if url.drivername != DRIVER:
            raise ValueError("harus berupa URL PostgreSQL (postgresql://...)")
        if not url.host or not url.database:
            raise ValueError("host dan nama database harus diisi")
        return SecretStr(url.render_as_string(hide_password=False))

    @field_validator("log_level", mode="before")
    @classmethod
    def _uppercase_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @property
    def database_url_masked(self) -> str:
        """URL database dengan password disamarkan, aman untuk dicetak di log."""
        return make_url(self.database_url.get_secret_value()).render_as_string(hide_password=True)


@lru_cache
def get_settings() -> Settings:
    """Baca konfigurasi sekali; gagal dengan pesan yang jelas bila ada yang kurang."""
    try:
        return Settings()
    except ValidationError as exc:
        # Hanya tampilkan nama field dan jenis kesalahannya, tanpa nilai input,
        # supaya secret tidak ikut tercetak.
        problems = "".join(
            f"\n  - {'.'.join(str(part) for part in error['loc']).upper()}: {error['msg']}"
            for error in exc.errors()
        )
        raise SystemExit(
            "Konfigurasi tidak valid. Periksa environment variable atau file .env:" + problems
        ) from None
