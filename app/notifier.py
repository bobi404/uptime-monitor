"""Notifikasi ke admin saat target mati atau pulih (Telegram dan/atau Discord)."""

from __future__ import annotations

import logging
from collections.abc import Coroutine
from dataclasses import dataclass

import httpx
from pydantic import SecretStr

from app.config import Settings

logger = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"
NOTIFY_TIMEOUT_SECONDS = 10.0


class DeliveryFailed(Exception):
    """Pengiriman gagal. Pesannya aman untuk dicatat: tidak memuat token atau URL webhook."""


@dataclass(frozen=True, slots=True)
class TelegramConfig:
    bot_token: SecretStr
    chat_id: str


class Notifier:
    """Mengirim pesan ke semua channel yang dikonfigurasi.

    Channel yang tidak diisi dilewati. Kegagalan mengirim hanya dicatat di log dan tidak
    mengganggu pengecekan berikutnya. Token bot dan URL webhook tidak pernah masuk log:
    pesan exception dari klien HTTP bisa memuat URL lengkap, jadi yang dicatat hanya jenis
    kesalahannya.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        telegram: TelegramConfig | None = None,
        discord_webhook_url: SecretStr | None = None,
    ) -> None:
        self._client = client
        self._telegram = telegram
        self._discord_webhook_url = discord_webhook_url

    @classmethod
    def from_settings(cls, client: httpx.AsyncClient, settings: Settings) -> Notifier:
        telegram = None
        if settings.notify_telegram_bot_token is not None and settings.notify_telegram_chat_id:
            telegram = TelegramConfig(
                settings.notify_telegram_bot_token, settings.notify_telegram_chat_id
            )
        return cls(
            client, telegram=telegram, discord_webhook_url=settings.notify_discord_webhook_url
        )

    @property
    def channels(self) -> list[str]:
        """Nama channel yang aktif, untuk dicatat di log saat mulai."""
        active = []
        if self._telegram is not None:
            active.append("telegram")
        if self._discord_webhook_url is not None:
            active.append("discord")
        return active

    async def send(self, text: str) -> None:
        """Kirim pesan ke semua channel aktif. Tidak pernah melempar exception."""
        if self._telegram is not None:
            await self._send_safely("telegram", self._send_telegram(text))
        if self._discord_webhook_url is not None:
            await self._send_safely("discord", self._send_discord(text))

    async def _send_safely(self, channel: str, send: Coroutine[None, None, None]) -> None:
        try:
            await send
        except DeliveryFailed as exc:
            logger.error(
                "Gagal mengirim notifikasi", extra={"channel": channel, "reason": str(exc)}
            )
        except Exception as exc:
            # Tanpa traceback: pesan exception tak terduga bisa memuat URL rahasia.
            logger.error(
                "Gagal mengirim notifikasi",
                extra={
                    "channel": channel,
                    "reason": f"kesalahan tak terduga ({type(exc).__name__})",
                },
            )

    async def _post(self, url: str, payload: dict[str, str]) -> httpx.Response:
        """POST JSON. Gagal di jaringan diganti `DeliveryFailed` yang pesannya bersih."""
        try:
            return await self._client.post(url, json=payload, timeout=NOTIFY_TIMEOUT_SECONDS)
        except httpx.HTTPError as exc:
            raise DeliveryFailed(f"pengiriman gagal ({type(exc).__name__})") from None

    async def _send_telegram(self, text: str) -> None:
        assert self._telegram is not None
        # URL memuat token bot: jangan pernah mencetak atau melempar URL ini.
        url = f"{TELEGRAM_API}/bot{self._telegram.bot_token.get_secret_value()}/sendMessage"
        response = await self._post(url, {"chat_id": self._telegram.chat_id, "text": text})
        # Telegram bisa membalas 200 dengan "ok": false.
        body = response.json() if response.status_code == 200 else {}
        if response.is_error or body.get("ok") is not True:
            description = str(body.get("description", "")).strip()
            raise DeliveryFailed(
                f"Telegram menolak pesan: HTTP {response.status_code} {description}".rstrip()
            )

    async def _send_discord(self, text: str) -> None:
        assert self._discord_webhook_url is not None
        response = await self._post(self._discord_webhook_url.get_secret_value(), {"content": text})
        if response.is_error:
            raise DeliveryFailed(f"Discord menolak pesan: HTTP {response.status_code}")
