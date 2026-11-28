"""Test notifikasi Telegram/Discord (tanpa jaringan: transport HTTP palsu)."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import SecretStr

from app.logging_setup import JsonFormatter
from app.notifier import Notifier, TelegramConfig
from tests.conftest import make_settings

TOKEN = "123456:TOKEN-RAHASIA"
WEBHOOK = "https://discord.com/api/webhooks/1/WEBHOOK-RAHASIA"


def make_notifier(handler, **channels) -> Notifier:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Notifier(client, **channels)


def telegram() -> TelegramConfig:
    return TelegramConfig(SecretStr(TOKEN), "4242")


def failures(caplog) -> list[tuple[str, str]]:
    """(channel, alasan) dari setiap record 'Gagal mengirim notifikasi'."""
    return [
        (record.channel, record.reason)
        for record in caplog.records
        if record.getMessage() == "Gagal mengirim notifikasi"
    ]


# ------------------------------------------------------------------ terkirim


async def test_telegram_sends_message_text():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    await make_notifier(handler, telegram=telegram()).send("🔴 DOWN: API")
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    assert json.loads(request.content) == {"chat_id": "4242", "text": "🔴 DOWN: API"}


async def test_discord_sends_message_content():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    await make_notifier(handler, discord_webhook_url=SecretStr(WEBHOOK)).send("🟢 PULIH: API")
    [request] = seen
    assert str(request.url) == WEBHOOK
    assert json.loads(request.content) == {"content": "🟢 PULIH: API"}


# ------------------------------------------------------------- gagal terkirim


async def test_telegram_ok_false_counts_as_failure(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "description": "Bad Request: chat not found"})

    with caplog.at_level("ERROR", logger="app.notifier"):
        await make_notifier(handler, telegram=telegram()).send("halo")  # tidak melempar exception
    assert failures(caplog) == [
        ("telegram", "Telegram menolak pesan: HTTP 200 Bad Request: chat not found")
    ]


async def test_http_error_is_logged_not_raised(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    notifier = make_notifier(handler, telegram=telegram(), discord_webhook_url=SecretStr(WEBHOOK))
    with caplog.at_level("ERROR", logger="app.notifier"):
        await notifier.send("halo")
    assert failures(caplog) == [
        ("telegram", "Telegram menolak pesan: HTTP 500"),
        ("discord", "Discord menolak pesan: HTTP 500"),
    ]


async def test_network_error_is_logged_with_its_type_only(caplog):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("waktu habis")

    with caplog.at_level("ERROR", logger="app.notifier"):
        await make_notifier(handler, telegram=telegram()).send("halo")
    assert failures(caplog) == [("telegram", "pengiriman gagal (ConnectTimeout)")]


async def test_one_failing_channel_does_not_block_the_other(caplog):
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        to_discord = "discord" in str(request.url)
        sent.append("discord" if to_discord else "telegram")
        if to_discord:
            return httpx.Response(204)
        raise httpx.ConnectError("jaringan mati")

    notifier = make_notifier(handler, telegram=telegram(), discord_webhook_url=SecretStr(WEBHOOK))
    with caplog.at_level("ERROR", logger="app.notifier"):
        await notifier.send("halo")
    assert sorted(sent) == ["discord", "telegram"]
    assert [channel for channel, _ in failures(caplog)] == ["telegram"]


async def test_secrets_never_appear_in_logs_even_if_the_error_contains_the_url(caplog):
    """Pesan exception httpx bisa memuat URL lengkap; log tetap harus bersih."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"gagal terhubung ke {request.url}")

    notifier = make_notifier(handler, telegram=telegram(), discord_webhook_url=SecretStr(WEBHOOK))
    with caplog.at_level("ERROR", logger="app.notifier"):
        await notifier.send("halo")
    logged = "\n".join(JsonFormatter().format(record) for record in caplog.records)
    assert "TOKEN-RAHASIA" not in logged
    assert "WEBHOOK-RAHASIA" not in logged
    assert len(failures(caplog)) == 2
    # Traceback exception asli (yang memuat URL) tidak ikut tercetak.
    assert all(record.exc_info is None for record in caplog.records)


async def test_without_channels_nothing_is_sent():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    notifier = make_notifier(handler)
    assert notifier.channels == []
    await notifier.send("halo")
    assert seen == []


# --------------------------------------------------------------- konfigurasi


def test_channels_from_settings():
    def channels(**overrides) -> list[str]:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(204))
        )
        return Notifier.from_settings(client, make_settings(**overrides)).channels

    assert channels() == []
    # Telegram baru aktif bila token dan chat id keduanya diisi.
    token = SecretStr(TOKEN)
    assert channels(notify_telegram_bot_token=token) == []
    assert channels(notify_telegram_chat_id="42") == []
    assert channels(notify_telegram_bot_token=token, notify_telegram_chat_id="42") == ["telegram"]
    assert channels(notify_discord_webhook_url=SecretStr(WEBHOOK)) == ["discord"]
    assert channels(
        notify_telegram_bot_token=token,
        notify_telegram_chat_id="42",
        notify_discord_webhook_url=SecretStr(WEBHOOK),
    ) == ["telegram", "discord"]


def test_notification_secrets_are_hidden_from_settings_repr():
    settings = make_settings(
        notify_telegram_bot_token=SecretStr(TOKEN),
        notify_discord_webhook_url=SecretStr(WEBHOOK),
    )
    assert TOKEN not in repr(settings)
    assert WEBHOOK not in repr(settings)


@pytest.mark.parametrize("channel", ["telegram", "discord"])
async def test_unexpected_error_is_reported_without_traceback(caplog, channel):
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("kegagalan tak terduga")

    channels = (
        {"telegram": telegram()}
        if channel == "telegram"
        else {"discord_webhook_url": SecretStr(WEBHOOK)}
    )
    with caplog.at_level("ERROR", logger="app.notifier"):
        await make_notifier(handler, **channels).send("halo")
    assert failures(caplog) == [(channel, "kesalahan tak terduga (RuntimeError)")]
