"""Autentikasi admin: cookie sesi bertanda tangan, perlindungan CSRF, dan pembatas login.

Tidak ada tabel user: username dan password admin berasal dari environment variable, dan
sesi disimpan di cookie yang ditandatangani dengan SECRET_KEY (stateless, tidak ada state
di memori aplikasi).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import deque

from fastapi import Request

from app.config import Settings

AUTH_KEY = "auth"
CSRF_KEY = "csrf"
CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"

# Berapa kali login boleh gagal dari satu alamat IP dalam jendela waktu.
LOGIN_MAX_FAILURES = 10
LOGIN_WINDOW_SECONDS = 300
# Batas atas jumlah IP yang dicatat, supaya memori tidak dibesarkan dari luar.
THROTTLE_MAX_KEYS = 10_000


class LoginRequired(Exception):
    """Request admin tanpa sesi yang valid."""


class CSRFRejected(Exception):
    """Token CSRF tidak ada atau tidak cocok dengan sesi."""


def _equal(left: str, right: str) -> bool:
    """Perbandingan yang waktunya tidak bergantung pada isi string."""
    return hmac.compare_digest(left.encode(), right.encode())


def session_marker(settings: Settings) -> str:
    """Ciri sesi admin. Berubah bila username/password diganti, sehingga semua sesi lama
    langsung tidak berlaku."""
    secret = f"{settings.admin_username}:{settings.admin_password.get_secret_value()}"
    return hashlib.sha256(secret.encode()).hexdigest()


def verify_credentials(settings: Settings, username: str, password: str) -> bool:
    return _equal(username, settings.admin_username) and _equal(
        password, settings.admin_password.get_secret_value()
    )


def start_session(request: Request, settings: Settings) -> None:
    """Mulai sesi admin setelah login berhasil. Sesi sebelumnya dibuang."""
    request.session.clear()
    request.session[AUTH_KEY] = session_marker(settings)
    request.session[CSRF_KEY] = secrets.token_urlsafe(32)


def is_authenticated(request: Request) -> bool:
    marker = request.session.get(AUTH_KEY)
    return isinstance(marker, str) and _equal(marker, session_marker(request.app.state.settings))


def csrf_token(request: Request) -> str:
    token = request.session.get(CSRF_KEY)
    return token if isinstance(token, str) else ""


def csrf_valid(request: Request, token: str) -> bool:
    expected = csrf_token(request)
    return bool(expected) and bool(token) and _equal(token, expected)


async def require_admin(request: Request) -> None:
    """Dependency: tolak request bila belum login sebagai admin."""
    if not is_authenticated(request):
        raise LoginRequired


async def require_csrf(request: Request) -> None:
    """Dependency: pastikan request mengubah data datang dari form di situs ini sendiri.

    Token dibaca dari header `X-CSRF-Token` atau dari field form `csrf_token`, lalu
    dibandingkan dengan token di sesi. Halaman lain tidak bisa membaca token ini karena
    tidak punya cookie sesi (SameSite=Lax).
    """
    token = request.headers.get(CSRF_HEADER) or ""
    if not token:
        value = (await request.form()).get(CSRF_FORM_FIELD)
        token = value if isinstance(value, str) else ""
    if not csrf_valid(request, token):
        raise CSRFRejected


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


class LoginThrottle:
    """Membatasi login yang gagal berulang dari satu alamat IP.

    Catatannya hanya di memori proses ini (hilang saat aplikasi restart), yang cukup
    untuk memperlambat percobaan menebak password.
    """

    def __init__(
        self, max_failures: int = LOGIN_MAX_FAILURES, window_seconds: int = LOGIN_WINDOW_SECONDS
    ) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}

    def retry_after(self, key: str) -> int:
        """Detik sampai alamat ini boleh mencoba lagi; 0 berarti boleh sekarang."""
        self._prune(key)
        failures = self._failures.get(key)
        if not failures or len(failures) < self.max_failures:
            return 0
        elapsed = time.monotonic() - failures[0]
        return max(1, int(self.window_seconds - elapsed) + 1)

    def record_failure(self, key: str) -> None:
        if len(self._failures) >= THROTTLE_MAX_KEYS:
            for known in list(self._failures):
                self._prune(known)
        if len(self._failures) >= THROTTLE_MAX_KEYS and key not in self._failures:
            self._failures.clear()
        self._failures.setdefault(key, deque()).append(time.monotonic())

    def reset(self, key: str) -> None:
        self._failures.pop(key, None)

    def _prune(self, key: str) -> None:
        failures = self._failures.get(key)
        if failures is None:
            return
        cutoff = time.monotonic() - self.window_seconds
        while failures and failures[0] < cutoff:
            failures.popleft()
        if not failures:
            del self._failures[key]
