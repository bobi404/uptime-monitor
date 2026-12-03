"""Worker: proses terpisah yang mengecek semua target aktif sesuai intervalnya.

Jalankan dengan: python -m app.worker

Setiap tick (1 detik) daftar target aktif dibaca dari database. Target yang sudah waktunya
dicek dijalankan sebagai task tersendiri, dengan jumlah pengecekan bersamaan yang dibatasi.
Saat menerima SIGTERM/SIGINT, worker berhenti menjadwalkan cek baru dan menunggu cek yang
sedang berjalan selesai sebelum keluar.

Hanya boleh ada satu worker per database: saat mulai, worker mengambil advisory lock
PostgreSQL. Bila worker lain sudah memegangnya, worker ini keluar dengan kode 1.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from datetime import UTC, datetime

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker

from app import service
from app.checker import USER_AGENT, CheckOutcome, check
from app.config import get_settings
from app.db import create_engine, create_session_factory, create_single_connection_engine
from app.formatting import format_datetime, format_duration
from app.logging_setup import setup_logging
from app.models import Target
from app.notifier import Notifier
from app.service import Transition

logger = logging.getLogger("app.worker")

# Seberapa sering daftar target dibaca dan dijadwalkan ulang.
TICK_SECONDS = 1.0
# Seberapa sering hasil cek lama dibersihkan.
PURGE_INTERVAL_SECONDS = 3600.0
# Batas waktu menunggu pengecekan yang sedang berjalan saat worker dihentikan.
SHUTDOWN_GRACE_SECONDS = 10.0
# Nomor tetap untuk advisory lock "satu worker per database" (angka apa pun cukup, asal
# tidak dipakai aplikasi lain di database yang sama).
LEADER_LOCK_ID = 2026112701


def build_message(name: str, outcome: CheckOutcome, transition: Transition) -> str:
    """Isi pesan notifikasi untuk satu perubahan status."""
    now = format_datetime(datetime.now(UTC))
    if transition.kind == "down":
        detail = outcome.error_message or f"Status {outcome.status_code}"
        return f"🔴 DOWN: {name}\n{detail}\nWaktu: {now}"
    return f"🟢 PULIH: {name}\nMati selama {format_duration(transition.duration)}\nWaktu: {now}"


class Worker:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient,
        notifier: Notifier,
        *,
        concurrency: int,
        allow_private: bool,
        retention_days: int,
    ) -> None:
        self.session_factory = session_factory
        self.client = client
        self.notifier = notifier
        self.allow_private = allow_private
        self.retention_days = retention_days
        self.semaphore = asyncio.Semaphore(concurrency)
        # Jadwal berikutnya per target (monotonic). Di memori saja: saat worker mulai,
        # semua target langsung dicek, jadi tidak perlu disimpan di database.
        self.next_run: dict[int, float] = {}
        self.in_flight: set[int] = set()
        self.tasks: set[asyncio.Task[None]] = set()

    async def check_target(self, target: Target) -> None:
        """Cek satu target, simpan hasilnya, lalu beri tahu admin bila status berubah."""
        self.in_flight.add(target.id)
        try:
            async with self.semaphore:
                outcome = await check(
                    self.client,
                    target.url,
                    timeout_seconds=target.timeout_seconds,
                    expected_status=target.expected_status,
                    allow_private=self.allow_private,
                )
            fields = {
                "target": target.name,
                "is_up": outcome.is_up,
                "status_code": outcome.status_code,
                "response_time_ms": outcome.response_time_ms,
            }
            transition = await service.record_check(self.session_factory, target, outcome)
            if transition is None:
                logger.debug("Hasil cek", extra=fields)
                return
            if transition.kind == "down":
                logger.warning("Target DOWN", extra=fields)
            else:
                logger.info("Target PULIH", extra=fields)
            await self.notifier.send(build_message(target.name, outcome, transition))
        except Exception:
            # Kegagalan menyimpan (misalnya database tidak terjangkau) tidak boleh
            # menghentikan worker; hasil cek ini hilang dan dicatat di log.
            logger.exception("Hasil cek tidak bisa diproses", extra={"target": target.name})
        finally:
            self.in_flight.discard(target.id)

    async def tick(self) -> None:
        """Jadwalkan target yang sudah waktunya dicek."""
        async with self.session_factory() as session:
            targets = await service.active_targets(session)

        now = time.monotonic()
        active_ids = {target.id for target in targets}
        for target_id in list(self.next_run):
            if target_id not in active_ids:
                del self.next_run[target_id]

        for target in targets:
            due_at = self.next_run.get(target.id)
            # Target yang sedang dicek tidak dijadwalkan ulang.
            if (due_at is None or now >= due_at) and target.id not in self.in_flight:
                self.next_run[target.id] = now + target.interval_seconds
                task = asyncio.create_task(self.check_target(target), name=f"check-{target.id}")
                self.tasks.add(task)
                task.add_done_callback(self.tasks.discard)

    async def purge(self) -> None:
        if self.retention_days <= 0:
            return
        async with self.session_factory() as session, session.begin():
            deleted = await service.purge_old_results(session, self.retention_days)
        if deleted:
            logger.info(
                "Data hasil cek lama dihapus",
                extra={"deleted": deleted, "retention_days": self.retention_days},
            )

    async def run(self, stop: asyncio.Event) -> None:
        last_purge = -PURGE_INTERVAL_SECONDS  # bersihkan sekali saat mulai
        while not stop.is_set():
            try:
                await self.tick()
            except Exception:
                logger.exception("Daftar target tidak bisa dibaca; coba lagi pada tick berikutnya")

            if time.monotonic() - last_purge >= PURGE_INTERVAL_SECONDS:
                last_purge = time.monotonic()
                try:
                    await self.purge()
                except Exception:
                    logger.exception("Pembersihan data lama gagal")

            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), TICK_SECONDS)

        await self.drain()

    async def drain(self) -> None:
        """Tunggu pengecekan yang sedang berjalan, dengan batas waktu."""
        if not self.tasks:
            return
        logger.info("Menunggu pengecekan yang sedang berjalan", extra={"count": len(self.tasks)})
        _, pending = await asyncio.wait(set(self.tasks), timeout=SHUTDOWN_GRACE_SECONDS)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)


async def try_acquire_leader_lock(connection: AsyncConnection) -> bool:
    """Ambil kunci "satu-satunya worker" dari database. True bila berhasil.

    Dua worker yang berjalan bersamaan akan mengecek target dua kali dan mengirim
    notifikasi ganda. Kunci ini (advisory lock tingkat sesi PostgreSQL) membuat worker
    kedua menolak jalan. Kunci lepas sendiri saat worker berhenti atau mati.
    """
    acquired = await connection.scalar(select(func.pg_try_advisory_lock(LEADER_LOCK_ID)))
    # Akhiri transaksinya agar koneksi tidak menggantung sebagai "idle in transaction";
    # kunci tingkat sesi tetap terpegang sampai koneksinya ditutup.
    await connection.commit()
    return bool(acquired)


async def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_level)

    engine = create_engine(
        settings.database_url.get_secret_value(),
        pool_size=settings.check_concurrency,
        max_overflow=2,
    )
    lock_engine = create_single_connection_engine(settings.database_url.get_secret_value())
    lock_connection = await lock_engine.connect()
    if not await try_acquire_leader_lock(lock_connection):
        await lock_connection.close()
        await lock_engine.dispose()
        await engine.dispose()
        logger.error(
            "Worker lain sudah berjalan untuk database ini; worker ini berhenti",
            extra={"database": settings.database_url_masked},
        )
        raise SystemExit(1)

    session_factory = create_session_factory(engine)
    client = httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept": "*/*"},
        follow_redirects=False,
        limits=httpx.Limits(
            max_connections=settings.check_concurrency + 2, max_keepalive_connections=0
        ),
    )
    notifier = Notifier.from_settings(client, settings)
    worker = Worker(
        session_factory,
        client,
        notifier,
        concurrency=settings.check_concurrency,
        allow_private=settings.allow_private_networks,
        retention_days=settings.retention_days,
    )

    # Pasang penangan sinyal SEBELUM mencatat "Worker dimulai": test (dan `docker stop`)
    # bisa mengirim SIGTERM begitu log itu muncul. Kalau penanganya belum terpasang,
    # proses mati mendadak (kode -15) alih-alih berhenti dengan rapi.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal_number, stop.set)

    logger.info(
        "Worker dimulai",
        extra={
            "database": settings.database_url_masked,
            "check_concurrency": settings.check_concurrency,
            "allow_private_networks": settings.allow_private_networks,
            "retention_days": settings.retention_days,
            "notifikasi": ", ".join(notifier.channels) or "tidak ada",
        },
    )

    try:
        await worker.run(stop)
    finally:
        await client.aclose()
        # Menutup koneksi kunci melepaskan kuncinya untuk worker berikutnya.
        await lock_connection.close()
        await lock_engine.dispose()
        await engine.dispose()
    logger.info("Worker berhenti")


if __name__ == "__main__":
    asyncio.run(main())
