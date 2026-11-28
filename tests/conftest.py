"""Fixture test.

Test yang memakai database dijalankan terhadap PostgreSQL sungguhan (TEST_DATABASE_URL,
default: database `uptime_test` di localhost). Skemanya dibuat dengan migrasi Alembic
yang sama dengan yang dipakai aplikasi, jadi migrasi ikut teruji.
"""

from __future__ import annotations

import asyncio
import html as html_module
import os
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.db import create_engine, create_session_factory
from app.main import create_app
from app.models import Target

ROOT = Path(__file__).resolve().parent.parent
TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://uptime:uptime@localhost:5432/uptime_test"
)
ALL_TABLES = "check_stats, check_results, incidents, targets"

ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "kata-sandi-untuk-test"
# Target baru selalu dicentang "aktif" kecuali field ini dilewati.
TARGET = {
    "name": "API Utama",
    "url": "http://127.0.0.1:9/",
    "interval_seconds": "60",
    "timeout_seconds": "10",
    "expected_status": "200",
    "is_active": "on",
}
HTMX = {"HX-Request": "true"}


def make_settings(**overrides: Any) -> Settings:
    """Konfigurasi untuk test: tidak membaca file .env, alamat internal diizinkan."""
    values: dict[str, Any] = {
        "database_url": SecretStr(TEST_DATABASE_URL),
        "admin_username": ADMIN_USERNAME,
        "admin_password": SecretStr(ADMIN_PASSWORD),
        "secret_key": SecretStr("kunci-tes-" + "x" * 48),
        "allow_private_networks": True,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture(scope="session")
def database_url() -> str:
    return TEST_DATABASE_URL


@pytest.fixture(scope="session")
def _schema(database_url: str) -> None:
    """Terapkan migrasi ke database test (sinkron, di luar event loop)."""
    config = Config(ROOT / "alembic.ini")
    config.attributes["database_url"] = database_url
    try:
        command.upgrade(config, "head")
    except SQLAlchemyError as exc:  # pragma: no cover - hanya saat database tidak tersedia
        pytest.fail(
            f"Database test tidak bisa dijangkau: {TEST_DATABASE_URL}\n"
            "Jalankan PostgreSQL dan buat database uptime_test (lihat README).\n"
            f"Detail: {exc}"
        )


async def clear_tables(engine) -> None:
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {ALL_TABLES} RESTART IDENTITY CASCADE"))


@pytest.fixture
async def db(_schema: None, database_url: str):
    """Session factory ke database test yang dikosongkan sebelum dan sesudah tiap test."""
    engine = create_engine(database_url, pool_size=4, max_overflow=4)
    await clear_tables(engine)
    yield create_session_factory(engine)
    await clear_tables(engine)
    await engine.dispose()


async def make_target(factory, **fields: Any) -> Target:
    """Simpan satu target langsung ke database (tanpa lewat API)."""
    values: dict[str, Any] = {
        "name": "API",
        "url": "http://127.0.0.1:9/",
        "interval_seconds": 60,
        "timeout_seconds": 5,
        "expected_status": 200,
        "is_active": True,
    }
    values.update(fields)
    target = Target(**values)
    async with factory() as session, session.begin():
        session.add(target)
        await session.flush()
    return target


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest.fixture
async def client(settings: Settings, db):
    """Klien HTTP terhubung langsung ke aplikasi (tanpa server)."""
    application = create_app(settings)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application), base_url="http://testserver"
    ) as http:
        yield http
    # Lifespan tidak berjalan di sini, jadi engine aplikasi ditutup manual.
    await application.app.state.engine.dispose()


@pytest.fixture
async def app_factory(db):
    """Membuat klien dengan konfigurasi lain apa pun; engine-nya ditutup setelah test."""
    created = []

    def make(settings: Settings, *, raise_app_exceptions: bool = True) -> httpx.AsyncClient:
        application = create_app(settings)
        created.append(application)
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(
                app=application, raise_app_exceptions=raise_app_exceptions
            ),
            base_url="http://testserver",
        )

    yield make
    for application in created:
        await application.app.state.engine.dispose()


@pytest.fixture
async def admin(client) -> httpx.AsyncClient:
    """Klien yang sudah login sebagai admin."""
    response = await client.post(
        "/login", data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 303
    return client


def csrf_from_panel(html: str) -> str:
    """Token CSRF yang dikirim panel admin lewat header (atribut hx-headers)."""
    return re.search(r"""hx-headers='\{"X-CSRF-Token": "([^"]+)"\}'""", html).group(1)


async def get_csrf(client: httpx.AsyncClient) -> str:
    return csrf_from_panel((await client.get("/admin/targets")).text)


async def htmx_headers(client: httpx.AsyncClient) -> dict[str, str]:
    """Header yang dikirim htmx untuk aksi admin: penanda HTMX + token CSRF."""
    return {**HTMX, "X-CSRF-Token": await get_csrf(client)}


async def add_target(client: httpx.AsyncClient, **changes: str) -> httpx.Response:
    """Kirim formulir tambah target yang valid, seperti htmx mengirimkannya dari browser."""
    return await client.post(
        "/admin/targets", data={**TARGET, **changes}, headers=await htmx_headers(client)
    )


def plain(markup: str) -> str:
    """Teks HTML dengan entitas didekodekan dan whitespace diratakan, untuk asersi."""
    return " ".join(html_module.unescape(markup).split())


async def delete_target(
    client: httpx.AsyncClient, target_id: int, token: str | None = None
) -> httpx.Response:
    """Hapus target seperti htmx: DELETE dengan parameter di URL, token hanya lewat header."""
    if token is None:
        token = await get_csrf(client)
    return await client.request(
        "DELETE", f"/admin/targets/{target_id}", headers={**HTMX, "X-CSRF-Token": token}
    )


class StubServer:
    """Server HTTP palsu di 127.0.0.1.

    - respons umum: status `self.status` dengan header `self.headers`
    - path `/status/NNN`: selalu membalas kode NNN
    - path `/hook`: menerima POST webhook (membalas 204)
    Semua request yang masuk dicatat di `hits` sebagai (method, path, headers, body).
    """

    def __init__(self) -> None:
        self.status = 200
        self.headers: dict[str, str] = {}
        self.delay = 0.0
        self.hits: list[tuple[str, str, dict[str, str], bytes]] = []
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        assert self._server is not None
        host, port = self._server.sockets[0].getsockname()[:2]
        return f"http://{host}:{port}"

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = await reader.read(65536)
                if not chunk:
                    return
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, _, rest = lines[0].partition(" ")
            path = rest.rsplit(" ", 1)[0]
            headers: dict[str, str] = {}
            for line in lines[1:]:
                key, _, value = line.partition(":")
                headers[key.strip().lower()] = value.strip()
            while len(body) < int(headers.get("content-length") or 0):
                chunk = await reader.read(65536)
                if not chunk:
                    break
                body += chunk
            self.hits.append((method, path, headers, body))

            if self.delay:
                await asyncio.sleep(self.delay)

            payload = b"ok"
            status = self.status
            extra_headers = dict(self.headers)
            if path.startswith("/status/"):
                status = int(path.rsplit("/", 1)[1])
                payload = b""
            elif path == "/hook":
                status, payload = 204, b""
            head_lines = [
                f"HTTP/1.1 {status} X",
                f"Content-Length: {len(payload)}",
                "Connection: close",
            ]
            head_lines += [f"{key}: {value}" for key, value in extra_headers.items()]
            writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1") + payload)
            await writer.drain()
        finally:
            writer.close()


@pytest.fixture
async def stub() -> AsyncIterator[StubServer]:
    server = StubServer()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def eventually(condition, timeout: float = 5.0, interval: float = 0.05) -> None:
    """Tunggu sampai `condition()` (async) bernilai true, paling lama `timeout` detik."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await condition():
            return
        await asyncio.sleep(interval)
    raise AssertionError(f"Kondisi tidak terpenuhi dalam {timeout} detik")
