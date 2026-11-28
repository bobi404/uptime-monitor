"""Middleware ASGI: metrics trafik aplikasi dan header keamanan."""

from __future__ import annotations

import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.metrics import HttpMetrics

# Label `path` memakai pola rute (misalnya /targets/{id}), bukan path asli, supaya
# jumlah label tidak membesar tanpa batas.
UNMATCHED_PATH = "unmatched"

SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    # Semua aset berasal dari situs ini sendiri; tidak ada script/style inline.
    (
        b"content-security-policy",
        b"default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
        b"form-action 'self'",
    ),
)


class HttpMetricsMiddleware:
    """Mencatat jumlah dan durasi setiap request HTTP ke metrics `http_*`."""

    def __init__(self, app: ASGIApp, metrics: HttpMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            self.metrics.observe(
                scope["method"], route_pattern(scope), status, time.perf_counter() - started
            )


def route_pattern(scope: Scope) -> str:
    """Pola rute untuk label `path`: `/targets/{target_id}`, bukan `/targets/42`.

    Aplikasi yang di-mount (file statis) tidak menyisakan `route` di scope, tetapi
    `root_path`-nya berisi path mount. Bila tidak cocok dengan rute mana pun,
    dipakai label tetap supaya jumlah label tidak membesar tanpa batas.
    """
    route = scope.get("route")
    pattern = getattr(route, "path", None)
    if pattern:
        return pattern
    root_path = scope.get("root_path") or ""
    if root_path and root_path != (scope.get("app_root_path") or ""):
        return root_path
    return UNMATCHED_PATH


class SecurityHeadersMiddleware:
    """Menambahkan header keamanan dan aturan cache ke setiap respons, termasuk respons error."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("path", "").startswith("/static"):
            # Aset statis selalu divalidasi ulang (ETag) supaya perubahan langsung terlihat.
            cache_control = (b"cache-control", b"no-cache")
        else:
            # Halaman dibangun dari data database: tidak boleh di-cache.
            cache_control = (b"cache-control", b"no-store")

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), *SECURITY_HEADERS, cache_control]
            await send(message)

        await self.app(scope, receive, send_with_headers)
