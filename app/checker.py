"""Pengecekan satu target: validasi alamat (pencegahan SSRF), request HTTP, dan hasilnya.

Dipakai worker untuk mengecek target, dan dipakai form admin untuk memvalidasi URL
saat target disimpan.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = "UptimeMonitor/1.0"
# Alamat yang boleh dicoba bila satu host punya beberapa IP (IPv4 lebih dulu).
MAX_ADDRESS_ATTEMPTS = 4

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class InvalidUrl(Exception):
    """URL tidak berbentuk http(s) yang benar."""


class BlockedAddress(Exception):
    """URL menunjuk ke alamat internal sedangkan alamat internal tidak diizinkan."""


class DnsFailed(Exception):
    """Nama host tidak bisa diresolve."""


@dataclass(slots=True)
class CheckOutcome:
    """Hasil satu pengecekan."""

    is_up: bool
    # None bila tidak ada respons HTTP sama sekali.
    status_code: int | None
    response_time_ms: int
    error_message: str | None

    @property
    def duration_seconds(self) -> float:
        return self.response_time_ms / 1000


def parse_url(raw: str) -> httpx.URL:
    """Validasi bentuk URL. Melempar `InvalidUrl` dengan pesan yang bisa ditampilkan."""
    if any(character.isspace() or ord(character) < 32 or character == "\x7f" for character in raw):
        raise InvalidUrl("URL tidak boleh mengandung spasi atau karakter kontrol.")
    try:
        url = httpx.URL(raw)
        port = url.port
    except httpx.InvalidURL as exc:
        raise InvalidUrl("URL tidak bisa dibaca.") from exc

    if url.scheme not in ("http", "https"):
        raise InvalidUrl("URL harus diawali http:// atau https://.")
    if not url.raw_host:
        raise InvalidUrl("URL harus memuat nama host, misalnya https://contoh.id.")
    if url.userinfo:
        raise InvalidUrl("URL tidak boleh memuat username/password.")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidUrl("Port tidak valid.")
    return url


def effective_port(url: httpx.URL) -> int:
    return url.port if url.port is not None else (443 if url.scheme == "https" else 80)


async def resolve(url: httpx.URL) -> list[IPAddress]:
    """Selesaikan nama host menjadi daftar alamat IP (tanpa duplikat).

    Bila host sudah berupa IP literal, tidak ada query DNS.
    """
    host = url.raw_host.decode("ascii")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return [literal]

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, effective_port(url), family=socket.AF_UNSPEC, type=socket.SOCK_STREAM
        )
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise DnsFailed(str(exc)) from exc

    addresses: list[IPAddress] = []
    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise DnsFailed("tidak ada alamat")
    # IPv4 lebih dulu: banyak jaringan yang belum punya jalur IPv6.
    addresses.sort(key=lambda address: address.version, reverse=True)
    return addresses


def ensure_public(addresses: list[IPAddress]) -> None:
    """Tolak alamat loopback, privat, link-local, reserved, dan multicast."""
    for address in addresses:
        if not address.is_global or address.is_multicast or address.is_reserved:
            raise BlockedAddress(f"{address} adalah alamat internal dan tidak diizinkan")


async def assert_url_allowed(url_text: str, *, allow_private: bool) -> None:
    """Validasi URL dan, bila alamat internal tidak diizinkan, pastikan host-nya publik.

    Bila DNS sedang gagal, URL tetap diterima di sini (target akan dicatat DOWN saat
    dicek). Alamat tetap diperiksa ulang setiap kali pengecekan di `check()`.
    """
    url = parse_url(url_text)
    if allow_private:
        return
    try:
        addresses = await resolve(url)
    except DnsFailed:
        return
    ensure_public(addresses)


async def _fetch(
    client: httpx.AsyncClient,
    url: httpx.URL,
    address: IPAddress,
    timeout_seconds: int,
) -> int:
    """Kirim GET ke `address` seolah-olah untuk host asli. Mengembalikan status code.

    Koneksi sengaja dialamatkan ke IP hasil validasi (bukan ke nama host) supaya DNS
    tidak bisa "berubah pikiran" ke alamat internal di antara validasi dan koneksi.
    Nama host asli tetap dikirim lewat header Host dan SNI, jadi sertifikat TLS tetap
    diverifikasi terhadap nama host tersebut.
    """
    host = url.raw_host.decode("ascii")
    host_header = url.netloc.decode("ascii")
    is_literal = host == address.compressed or host == address.exploded
    if is_literal:
        request_url, extensions = url, None
    else:
        request_url = url.copy_with(host=address.compressed)
        extensions = {"sni_hostname": host} if url.scheme == "https" else None

    # Cookie dari respons tidak boleh ikut terkirim ke target lain yang berbagi IP.
    client.cookies.clear()
    request = client.build_request(
        "GET",
        request_url,
        headers={
            "Host": host_header,
            # Satu koneksi per pengecekan: koneksi TLS yang dibuat untuk hostname lain
            # tidak boleh dipakai ulang untuk request ini.
            "Connection": "close",
        },
        timeout=httpx.Timeout(timeout_seconds),
        extensions=extensions,
    )
    # Body tidak dibaca: cukup status code, lalu koneksi ditutup.
    response = await client.send(request, stream=True, follow_redirects=False)
    try:
        return response.status_code
    finally:
        await response.aclose()


def _connect_reason(exc: Exception) -> str:
    """Pesan singkat dari exception koneksi, tanpa detail yang terlalu panjang."""
    reason = str(exc) or type(exc).__name__
    return reason[:200]


async def check(
    client: httpx.AsyncClient,
    url_text: str,
    *,
    timeout_seconds: int,
    expected_status: int,
    allow_private: bool,
) -> CheckOutcome:
    """Cek satu URL dan kembalikan hasilnya. Tidak pernah melempar exception."""
    started = time.perf_counter()

    def elapsed_ms() -> int:
        return max(0, round((time.perf_counter() - started) * 1000))

    def down(status_code: int | None, message: str) -> CheckOutcome:
        return CheckOutcome(False, status_code, elapsed_ms(), message[:500])

    status: int | None = None
    try:
        url = parse_url(url_text)
        # Batas waktu total pengecekan, termasuk resolusi DNS.
        async with asyncio.timeout(timeout_seconds):
            addresses = await resolve(url)
            if not allow_private:
                ensure_public(addresses)

            last_error: Exception | None = None
            for address in addresses[:MAX_ADDRESS_ATTEMPTS]:
                try:
                    status = await _fetch(client, url, address, timeout_seconds)
                    break
                except httpx.ConnectError as exc:
                    # Gagal di tahap koneksi: coba alamat berikutnya bila ada.
                    last_error = exc
            if status is None:
                raise last_error if last_error is not None else httpx.ConnectError("koneksi gagal")

    except BlockedAddress as exc:
        return down(None, f"Diblokir: {exc}")
    except InvalidUrl as exc:
        return down(None, str(exc))
    except TimeoutError:
        return down(None, f"Timeout setelah {timeout_seconds} detik")
    except httpx.TimeoutException:
        return down(None, f"Timeout setelah {timeout_seconds} detik")
    except DnsFailed:
        return down(None, "DNS tidak bisa menyelesaikan nama host")
    except httpx.ConnectError as exc:
        return down(None, f"Tidak bisa terhubung: {_connect_reason(exc)}")
    except httpx.HTTPError as exc:
        return down(None, f"Kesalahan HTTP: {type(exc).__name__}")
    except Exception:
        # Kesalahan tak terduga dicatat lengkap, tapi tidak bocor ke halaman publik.
        logger.exception("Pengecekan gagal dengan kesalahan tak terduga")
        return down(None, "Kesalahan internal saat mengecek")

    if status == expected_status:
        return CheckOutcome(True, status, elapsed_ms(), None)
    return down(status, f"Status {status}, diharapkan {expected_status}")
