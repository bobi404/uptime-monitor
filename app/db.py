"""Koneksi database: engine dan session factory PostgreSQL."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# Batas waktu membuat koneksi (detik). Supaya /health dan worker cepat gagal
# saat database tidak bisa dijangkau, bukan menggantung menunggu TCP timeout.
CONNECT_TIMEOUT_SECONDS = 5


def create_engine(database_url: str, *, pool_size: int, max_overflow: int) -> AsyncEngine:
    """Buat engine async.

    `pool_pre_ping` membuat koneksi yang putus (misalnya database restart) dibuat ulang
    alih-alih memunculkan error di pemanggil.
    """
    return create_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """`expire_on_commit=False`: objek yang sudah di-commit masih bisa dibaca
    tanpa query ulang, jadi aman dipakai setelah transaksi selesai."""
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


def create_single_connection_engine(database_url: str) -> AsyncEngine:
    """Engine tanpa pool untuk satu koneksi khusus, misalnya kunci "satu worker".

    Di sini `close()` benar-benar menutup sesi database-nya (pada engine ber-pool,
    koneksi hanya dikembalikan ke pool dan sesinya tetap hidup).
    """
    return create_async_engine(
        database_url,
        poolclass=NullPool,
        connect_args={"connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
