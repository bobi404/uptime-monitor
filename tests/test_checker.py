"""Test logika pengecekan: request HTTP, timeout, dan pencegahan alamat internal."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx
import pytest

import app.checker as checker
from app.checker import BlockedAddress, InvalidUrl, check, ensure_public, parse_url
from tests.conftest import StubServer

CLOSED_PORT_URL = (
    "http://127.0.0.1:9/"  # port 9 (discard): hampir pasti tidak ada yang mendengarkan
)


async def run_check(
    url: str, *, expected: int = 200, timeout: int = 3, allow_private: bool = True
) -> checker.CheckOutcome:
    async with httpx.AsyncClient() as client:
        return await check(
            client,
            url,
            timeout_seconds=timeout,
            expected_status=expected,
            allow_private=allow_private,
        )


# ------------------------------------------------------------------ hasil cek


async def test_up_when_status_matches(stub: StubServer):
    outcome = await run_check(stub.url + "/health")
    assert outcome.is_up is True
    assert outcome.status_code == 200
    assert outcome.error_message is None
    assert outcome.response_time_ms >= 0


async def test_down_when_status_differs(stub: StubServer):
    outcome = await run_check(stub.url + "/status/503")
    assert outcome.is_up is False
    assert outcome.status_code == 503
    assert outcome.error_message == "Status 503, diharapkan 200"


async def test_expected_status_is_configurable(stub: StubServer):
    outcome = await run_check(stub.url + "/status/503", expected=503)
    assert outcome.is_up is True


async def test_redirect_is_not_followed(stub: StubServer):
    """Redirect tidak diikuti, jadi target publik tidak bisa dipakai menyentuh alamat lain."""
    stub.status = 302
    stub.headers = {"Location": CLOSED_PORT_URL + "rahasia"}
    outcome = await run_check(stub.url + "/", expected=302)
    assert outcome.is_up is True
    assert outcome.status_code == 302
    assert [hit[1] for hit in stub.hits] == ["/"]


async def test_connection_refused():
    outcome = await run_check(CLOSED_PORT_URL, timeout=2)
    assert outcome.is_up is False
    assert outcome.status_code is None
    assert outcome.error_message is not None
    assert outcome.error_message.startswith("Tidak bisa terhubung")


async def test_timeout(stub: StubServer):
    stub.delay = 3.0
    outcome = await run_check(stub.url, timeout=1)
    assert outcome.is_up is False
    assert outcome.status_code is None
    assert outcome.error_message == "Timeout setelah 1 detik"
    assert outcome.response_time_ms >= 900


async def test_dns_failure(monkeypatch):
    async def fail(*args, **kwargs):
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fail)
    outcome = await run_check("http://target-tidak-ada.invalid/")
    assert outcome.is_up is False
    assert outcome.error_message == "DNS tidak bisa menyelesaikan nama host"


# ----------------------------------------------- permintaan yang dikirim target


async def test_sends_get_with_original_host_and_path(stub: StubServer):
    """Koneksi dialamatkan ke IP, tetapi target menerima Host dan path yang asli."""
    port = stub.url.rsplit(":", 1)[1]
    outcome = await run_check(f"http://localhost:{port}/ping?a=1")
    assert outcome.is_up is True
    method, path, headers, _ = stub.hits[0]
    assert method == "GET"
    assert path == "/ping?a=1"
    assert headers["host"] == f"localhost:{port}"


async def test_falls_back_to_next_address(stub: StubServer, monkeypatch):
    """Bila koneksi ke alamat pertama gagal, alamat berikutnya dicoba."""
    addresses = [ipaddress.ip_address("127.0.0.2"), ipaddress.ip_address("127.0.0.1")]
    real_fetch = checker._fetch

    async def fake_resolve(url):
        return addresses

    async def fake_fetch(client, url, address, timeout_seconds):
        if address == addresses[0]:
            raise httpx.ConnectError("koneksi ditolak")
        return await real_fetch(client, url, address, timeout_seconds)

    monkeypatch.setattr(checker, "resolve", fake_resolve)
    monkeypatch.setattr(checker, "_fetch", fake_fetch)
    outcome = await run_check(f"http://example.test:{stub.url.rsplit(':', 1)[1]}/")
    assert outcome.is_up is True
    assert len(stub.hits) == 1


async def test_last_connect_error_is_reported(stub: StubServer, monkeypatch):
    """Bila semua alamat gagal, hasilnya DOWN dengan alasan koneksi."""

    async def fake_fetch(client, url, address, timeout_seconds):
        raise httpx.ConnectError("koneksi ditolak")

    monkeypatch.setattr(checker, "_fetch", fake_fetch)
    outcome = await run_check(stub.url)
    assert outcome.is_up is False
    assert outcome.error_message == "Tidak bisa terhubung: koneksi ditolak"


async def test_cookies_are_not_shared_between_targets(stub: StubServer):
    stub.headers = {"Set-Cookie": "sesi=rahasia"}
    async with httpx.AsyncClient() as client:
        await check(client, stub.url, timeout_seconds=3, expected_status=200, allow_private=True)
        await check(
            client, stub.url + "/kedua", timeout_seconds=3, expected_status=200, allow_private=True
        )
    assert all("cookie" not in headers for _, _, headers, _ in stub.hits)


# ------------------------------------------------------- alamat internal (SSRF)


async def test_private_address_blocked_by_default(stub: StubServer):
    outcome = await run_check(stub.url, allow_private=False)
    assert outcome.is_up is False
    assert outcome.error_message is not None
    assert outcome.error_message.startswith("Diblokir")
    assert stub.hits == []  # tidak ada request yang dikirim


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.100.100.100",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "224.0.0.1",
    ],
)
def test_ensure_public_rejects_internal_addresses(address: str):
    with pytest.raises(BlockedAddress):
        ensure_public([ipaddress.ip_address(address)])


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700::1111"])
def test_ensure_public_accepts_public_addresses(address: str):
    ensure_public([ipaddress.ip_address(address)])


def test_ensure_public_rejects_when_any_address_is_internal():
    with pytest.raises(BlockedAddress):
        ensure_public([ipaddress.ip_address("8.8.8.8"), ipaddress.ip_address("10.0.0.1")])


# ------------------------------------------------------------------- URL valid


@pytest.mark.parametrize(
    "url",
    [
        "ftp://contoh.id",
        "file:///etc/passwd",
        "contoh.id",
        "http://",
        "http:///path",
        "http:contoh.id",
        "http://user:pass@contoh.id/",
        "http://contoh.id:port-salah/",
        "http://contoh.id:99999/",
        "http://contoh .id/",
        "http://contoh.id/\n",
    ],
)
def test_parse_url_rejects_invalid_urls(url: str):
    with pytest.raises(InvalidUrl):
        parse_url(url)


@pytest.mark.parametrize(
    "url, scheme, host, port",
    [
        ("https://contoh.id", "https", b"contoh.id", None),
        ("http://contoh.id:8080/health?x=1#frag", "http", b"contoh.id", 8080),
        ("http://[::1]:8080/", "http", b"::1", 8080),
    ],
)
def test_parse_url_accepts_valid_urls(url: str, scheme: str, host: bytes, port: int | None):
    parsed = parse_url(url)
    assert (parsed.scheme, parsed.raw_host, parsed.port) == (scheme, host, port)
