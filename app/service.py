"""Baca/tulis data pemantauan. Dipakai bersama oleh app (halaman, metrics) dan worker."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checker import CheckOutcome
from app.metrics import DURATION_BUCKETS, MonitorSnapshot, MonitorTarget
from app.models import CheckResult, CheckStats, Incident, Target
from app.models import CheckResult as CheckResultModel  # noqa: F401  (dipakai lewat CheckResult)

logger = logging.getLogger(__name__)

# Jendela untuk persentase uptime dan grafik waktu respons.
STATUS_WINDOW = timedelta(hours=24)
# Grafik 24 jam dibagi menjadi 144 bucket 10 menit.
HISTORY_BUCKET = timedelta(minutes=10)
CHART_SLOTS = int(STATUS_WINDOW / HISTORY_BUCKET)
RECENT_CHECKS_LIMIT = 30
RECENT_INCIDENTS_LIMIT = 20


@dataclass(slots=True)
class Transition:
    """Perubahan status yang perlu diberitahu ke admin."""

    kind: Literal["down", "up"]
    started_at: datetime
    # Hanya terisi untuk "up": kapan insiden selesai.
    resolved_at: datetime | None = None

    @property
    def duration(self) -> timedelta:
        end = self.resolved_at if self.resolved_at is not None else datetime.now(UTC)
        return end - self.started_at


def open_incident_stmt(target_id: int):
    return select(Incident).where(Incident.target_id == target_id, Incident.resolved_at.is_(None))


async def record_check(
    session_factory: async_sessionmaker[AsyncSession],
    target: Target,
    outcome: CheckOutcome,
) -> Transition | None:
    """Simpan satu hasil cek dalam satu transaksi.

    Sekalian memperbarui penghitung metrics dan insiden: insiden dibuka saat target
    tercatat DOWN tanpa ada insiden terbuka, dan ditutup saat target tercatat UP.
    Mengembalikan `Transition` bila status berubah (down/up), selain itu None.
    """
    now = datetime.now(UTC)
    async with session_factory() as session, session.begin():
        session.add(
            CheckResult(
                target_id=target.id,
                checked_at=now,
                is_up=outcome.is_up,
                status_code=outcome.status_code,
                response_time_ms=outcome.response_time_ms,
                error_message=outcome.error_message,
            )
        )

        # Nilai awal diisi eksplisit: default kolom baru berlaku saat INSERT dan
        # tidak mengisi atribut objek yang masih baru.
        stats = await session.get(CheckStats, target.id)
        if stats is None:
            stats = CheckStats(
                target_id=target.id,
                up_count=0,
                down_count=0,
                duration_count=0,
                duration_sum_ms=0.0,
                duration_buckets=[0] * len(DURATION_BUCKETS),
            )
            session.add(stats)
        stats.up_count += int(outcome.is_up)
        stats.down_count += int(not outcome.is_up)
        stats.duration_count += 1
        stats.duration_sum_ms += outcome.response_time_ms
        # Daftar baru, bukan perubahan di tempat, supaya SQLAlchemy mendeteksi perubahannya.
        stats.duration_buckets = [
            count + int(outcome.duration_seconds <= limit)
            for count, limit in zip(stats.duration_buckets, DURATION_BUCKETS, strict=True)
        ]

        incident = (await session.execute(open_incident_stmt(target.id))).scalar_one_or_none()
        if not outcome.is_up and incident is None:
            session.add(Incident(target_id=target.id, started_at=now))
            return Transition("down", started_at=now)
        if outcome.is_up and incident is not None:
            incident.resolved_at = now
            return Transition("up", started_at=incident.started_at, resolved_at=now)
    return None


async def close_open_incident(session: AsyncSession, target_id: int) -> None:
    """Tutup insiden yang masih terbuka (dipanggil saat target dijadikan tidak aktif)."""
    incident = (await session.execute(open_incident_stmt(target_id))).scalar_one_or_none()
    if incident is not None:
        incident.resolved_at = datetime.now(UTC)


async def purge_old_results(session: AsyncSession, retention_days: int) -> int:
    """Hapus hasil cek yang lebih tua dari `retention_days`. Mengembalikan jumlah baris."""
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    result = await session.execute(delete(CheckResult).where(CheckResult.checked_at < cutoff))
    return result.rowcount or 0


async def active_targets(session: AsyncSession) -> list[Target]:
    stmt = (
        select(Target)
        .where(Target.is_active.is_(True))
        .order_by(func.lower(Target.name), Target.id)
    )
    return list((await session.execute(stmt)).scalars())


async def latest_results(
    session: AsyncSession, target_ids: Sequence[int]
) -> dict[int, CheckResult]:
    """Hasil cek terbaru per target.

    `DISTINCT ON (target_id)` memakai index (target_id, checked_at), jadi hanya satu baris
    yang dibaca per target, berapapun panjang riwayatnya.
    """
    if not target_ids:
        return {}
    stmt = (
        select(CheckResult)
        .ext(distinct_on(CheckResult.target_id))
        .where(CheckResult.target_id.in_(target_ids))
        .order_by(CheckResult.target_id, CheckResult.checked_at.desc())
    )
    return {row.target_id: row for row in (await session.execute(stmt)).scalars()}


async def uptime_totals(
    session: AsyncSession, target_ids: Sequence[int], window: timedelta = STATUS_WINDOW
) -> dict[int, tuple[int, int]]:
    """Jumlah cek (total, up) per target dalam `window` terakhir."""
    if not target_ids:
        return {}
    cutoff = datetime.now(UTC) - window
    stmt = (
        select(
            CheckResult.target_id,
            func.count().label("total"),
            func.count().filter(CheckResult.is_up).label("up"),
        )
        .where(CheckResult.target_id.in_(target_ids), CheckResult.checked_at >= cutoff)
        .group_by(CheckResult.target_id)
    )
    return {row.target_id: (row.total, row.up) for row in (await session.execute(stmt))}


async def monitor_snapshot(session: AsyncSession) -> MonitorSnapshot:
    """Nilai metrics monitor_* untuk semua target aktif."""
    targets = (
        (
            await session.execute(
                select(Target).where(Target.is_active.is_(True)).order_by(Target.id)
            )
        )
        .scalars()
        .all()
    )
    if not targets:
        return MonitorSnapshot()
    target_ids = [target.id for target in targets]
    latest = await latest_results(session, target_ids)
    last_checked_at = await session.scalar(select(func.max(CheckResult.checked_at)))
    stats_rows = (
        await session.execute(select(CheckStats).where(CheckStats.target_id.in_(target_ids)))
    ).scalars()
    stats_by_id = {stats.target_id: stats for stats in stats_rows}

    items: list[MonitorTarget] = []
    for target in targets:
        last = latest.get(target.id)
        stats = stats_by_id.get(target.id)
        items.append(
            MonitorTarget(
                name=target.name,
                is_up=last.is_up if last is not None else None,
                up_count=stats.up_count if stats is not None else 0,
                down_count=stats.down_count if stats is not None else 0,
                duration_count=stats.duration_count if stats is not None else 0,
                duration_sum_seconds=stats.duration_sum_ms / 1000 if stats is not None else 0.0,
                duration_buckets=list(stats.duration_buckets) if stats is not None else [],
            )
        )
    return MonitorSnapshot(
        targets=items,
        last_check_timestamp=last_checked_at.timestamp() if last_checked_at else None,
    )


@dataclass(slots=True)
class HistoryBucket:
    """Ringkasan hasil cek dalam satu bucket waktu (untuk grafik)."""

    start: datetime
    total: int
    up: int
    # Waktu respons dihitung dari cek yang berhasil saja (None bila tidak ada yang
    # berhasil): cek yang timeout akan membuat sumbu grafik melonjak.
    avg_ms: float | None
    max_ms: int | None

    @property
    def is_down(self) -> bool:
        return self.up < self.total


def bucket_start(moment: datetime, bucket: timedelta = HISTORY_BUCKET) -> datetime:
    """Dibulatkan ke bawah ke batas bucket (bucket harus berupa jumlah menit bulat < 60)."""
    minutes = bucket.seconds // 60
    truncated = moment.replace(second=0, microsecond=0)
    return truncated - timedelta(minutes=truncated.minute % minutes)


async def response_history(
    session: AsyncSession,
    target_id: int,
    window: timedelta = STATUS_WINDOW,
    bucket: timedelta = HISTORY_BUCKET,
) -> list[HistoryBucket]:
    """Per bucket dalam `window` terakhir: jumlah cek, jumlah yang berhasil, serta
    rata-rata dan maksimum waktu respons cek yang berhasil.

    Bucket dihitung dari `bucket_start(now - window)`, jadi hasilnya selalu sejajar
    dengan slot grafik (`CHART_SLOTS` pertama dari `bucket_start(now)`).
    """
    start = bucket_start(datetime.now(UTC) - window, bucket)
    bucket_expr = func.date_bin(bucket, CheckResult.checked_at, start)
    stmt = (
        select(
            bucket_expr.label("bucket_start"),
            func.count().label("total"),
            func.count().filter(CheckResult.is_up).label("up"),
            func.avg(CheckResult.response_time_ms).filter(CheckResult.is_up).label("avg_ms"),
            func.max(CheckResult.response_time_ms).filter(CheckResult.is_up).label("max_ms"),
        )
        .where(CheckResult.target_id == target_id, CheckResult.checked_at >= start)
        .group_by(bucket_expr)
        .order_by(bucket_expr)
    )
    rows = (await session.execute(stmt)).all()
    return [
        HistoryBucket(
            start=row.bucket_start,
            total=row.total,
            up=row.up,
            avg_ms=float(row.avg_ms) if row.avg_ms is not None else None,
            max_ms=int(row.max_ms) if row.max_ms is not None else None,
        )
        for row in rows
    ]


async def recent_checks(
    session: AsyncSession, target_id: int, limit: int = RECENT_CHECKS_LIMIT
) -> list[CheckResult]:
    stmt = (
        select(CheckResult)
        .where(CheckResult.target_id == target_id)
        .order_by(CheckResult.checked_at.desc())
        .limit(limit)
    )
    return list((await session.execute(stmt)).scalars())


async def recent_incidents(
    session: AsyncSession, *, target_id: int | None = None, limit: int = RECENT_INCIDENTS_LIMIT
) -> list[tuple[Incident, str]]:
    """Insiden terbaru beserta nama targetnya (paling baru lebih dulu).

    Hanya untuk target yang aktif: target yang dijeda tidak ditampilkan ke publik.
    """
    stmt = (
        select(Incident, Target.name)
        .join(Target, Target.id == Incident.target_id)
        .where(Target.is_active.is_(True))
        .order_by(Incident.started_at.desc())
        .limit(limit)
    )
    if target_id is not None:
        stmt = stmt.where(Incident.target_id == target_id)
    return [(incident, name) for incident, name in (await session.execute(stmt))]
