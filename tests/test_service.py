"""Test lapisan data: penyimpanan hasil cek, insiden, penghitung metrics, dan kueri status."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from app import service
from app.checker import CheckOutcome
from app.models import CheckResult, CheckStats, Incident, Target
from tests.conftest import make_target

UP = CheckOutcome(True, 200, 120, None)
DOWN = CheckOutcome(False, None, 8, "Tidak bisa terhubung")


async def count(factory, model) -> int:
    async with factory() as session:
        return await session.scalar(select(func.count()).select_from(model))


# ---------------------------------------------------------- insiden & transisi


async def test_transitions_open_and_close_incident_once(db):
    target = await make_target(db)

    transition = await service.record_check(db, target, DOWN)
    assert transition is not None and transition.kind == "down"

    # Masih down: tidak ada insiden atau transisi baru.
    assert await service.record_check(db, target, DOWN) is None
    assert await count(db, Incident) == 1

    transition = await service.record_check(db, target, UP)
    assert transition is not None and transition.kind == "up"
    assert transition.resolved_at is not None

    # Masih up: tidak ada yang berubah.
    assert await service.record_check(db, target, UP) is None
    assert await count(db, Incident) == 1

    async with db() as session:
        incident = await session.get(Incident, 1)
        assert incident.resolved_at is not None
    assert transition.duration >= timedelta(0)


async def test_first_check_down_opens_incident(db):
    """Hasil cek pertama yang DOWN langsung dianggap mati (kriteria sukses PRD)."""
    target = await make_target(db)
    transition = await service.record_check(db, target, DOWN)
    assert transition is not None and transition.kind == "down"
    assert await count(db, Incident) == 1


async def test_down_again_after_recovery_opens_new_incident(db):
    target = await make_target(db)
    await service.record_check(db, target, DOWN)
    await service.record_check(db, target, UP)
    transition = await service.record_check(db, target, DOWN)
    assert transition is not None and transition.kind == "down"
    assert await count(db, Incident) == 2


async def test_close_open_incident(db):
    target = await make_target(db)
    await service.record_check(db, target, DOWN)
    async with db() as session, session.begin():
        await service.close_open_incident(session, target.id)
    async with db() as session:
        assert (await session.get(Incident, 1)).resolved_at is not None
    # Setelah diaktifkan lagi dan ternyata pulih: tidak ada notifikasi "pulih" palsu.
    assert await service.record_check(db, target, UP) is None


# ------------------------------------------------------------- penghitung metrics


async def test_check_result_is_stored(db):
    target = await make_target(db)
    await service.record_check(
        db, target, CheckOutcome(False, 503, 456, "Status 503, diharapkan 200")
    )
    async with db() as session:
        result = await session.scalar(select(CheckResult))
    assert result.target_id == target.id
    assert result.is_up is False
    assert result.status_code == 503
    assert result.response_time_ms == 456
    assert result.error_message == "Status 503, diharapkan 200"
    assert result.checked_at.tzinfo is not None


async def test_cumulative_counts_and_histogram(db):
    target = await make_target(db)
    await service.record_check(db, target, CheckOutcome(True, 200, 80, None))
    await service.record_check(db, target, CheckOutcome(False, None, 250, "gagal"))
    await service.record_check(db, target, CheckOutcome(True, 200, 1200, None))

    async with db() as session:
        stats = await session.get(CheckStats, target.id)
        snapshot = await service.monitor_snapshot(session)
    assert (stats.up_count, stats.down_count, stats.duration_count, stats.duration_sum_ms) == (
        2,
        1,
        3,
        1530.0,
    )
    # Bucket 0.1 / 0.25 / 0.5 / 1 / 2.5 / 5 / 10 detik, kumulatif.
    assert stats.duration_buckets == [1, 2, 2, 2, 3, 3, 3]

    [item] = snapshot.targets
    assert item.name == "API"
    assert item.is_up is True  # hasil terakhir
    assert (item.up_count, item.down_count) == (2, 1)
    assert item.duration_count == 3
    assert item.duration_buckets == [1, 2, 2, 2, 3, 3, 3]


async def test_monitor_snapshot_only_covers_active_targets(db):
    await make_target(db, name="Aktif")
    await make_target(db, name="Dijeda", is_active=False)
    async with db() as session:
        snapshot = await service.monitor_snapshot(session)
    assert [item.name for item in snapshot.targets] == ["Aktif"]
    assert snapshot.targets[0].is_up is None  # belum pernah dicek


async def test_counts_survive_purge(db):
    """Penghitung tidak ikut terhapus saat hasil cek lama dibersihkan."""
    target = await make_target(db)
    await service.record_check(db, target, UP)
    async with db() as session, session.begin():
        await session.execute(
            text("UPDATE check_results SET checked_at = checked_at - interval '40 days'")
        )
        deleted = await service.purge_old_results(session, 30)
    assert deleted == 1
    async with db() as session:
        snapshot = await service.monitor_snapshot(session)
    assert snapshot.targets[0].up_count == 1
    assert snapshot.targets[0].is_up is None  # riwayatnya sudah tidak ada


# ------------------------------------------------------------------- pembersihan


async def test_purge_old_results(db):
    target = await make_target(db)
    await service.record_check(db, target, UP)
    await service.record_check(db, target, UP)
    async with db() as session, session.begin():
        await session.execute(
            text(
                "UPDATE check_results SET checked_at = checked_at - interval '31 days' "
                "WHERE id = (SELECT min(id) FROM check_results)"
            )
        )
        await session.execute(
            text(
                "UPDATE check_results SET checked_at = checked_at - interval '29 days' "
                "WHERE id = (SELECT max(id) FROM check_results)"
            )
        )
        deleted = await service.purge_old_results(session, 30)
    assert deleted == 1
    assert await count(db, CheckResult) == 1


# ------------------------------------------------------------------ kueri status


async def insert_result_at(
    factory, target_id: int, when: datetime, *, is_up: bool, ms: int = 100
) -> None:
    async with factory() as session, session.begin():
        session.add(
            CheckResult(
                target_id=target_id,
                checked_at=when,
                is_up=is_up,
                status_code=200 if is_up else None,
                response_time_ms=ms,
            )
        )


async def insert_result(factory, target_id: int, age: timedelta, **fields) -> None:
    await insert_result_at(factory, target_id, datetime.now(UTC) - age, **fields)


async def test_latest_results(db):
    target = await make_target(db)
    await insert_result(db, target.id, timedelta(hours=2), is_up=True, ms=10)
    await insert_result(db, target.id, timedelta(minutes=5), is_up=False, ms=20)
    async with db() as session:
        latest = await service.latest_results(session, [target.id])
        assert await service.latest_results(session, []) == {}
    assert latest[target.id].is_up is False
    assert latest[target.id].response_time_ms == 20


async def test_uptime_totals_cover_24_hours_only(db):
    target = await make_target(db)
    await insert_result(db, target.id, timedelta(hours=1), is_up=True)
    await insert_result(db, target.id, timedelta(hours=2), is_up=False)
    await insert_result(db, target.id, timedelta(hours=25), is_up=True)  # di luar jendela
    async with db() as session:
        totals = await service.uptime_totals(session, [target.id])
    assert totals[target.id] == (2, 1)


async def test_response_history_averages_successful_checks_only(db):
    """Waktu respons dihitung dari cek yang berhasil saja; cek gagal tidak menarik sumbu."""
    now = datetime.now(UTC)
    target = await make_target(db)
    # Awal dua bucket penuh yang sudah lewat, jadi tidak tergantung menit saat test dijalankan.
    previous = service.bucket_start(now) - 2 * service.HISTORY_BUCKET
    older = previous - service.HISTORY_BUCKET

    # Bucket campuran: 2 berhasil (100 dan 300 ms) + 1 gagal (10.000 ms).
    await insert_result_at(db, target.id, previous + timedelta(minutes=1), is_up=True, ms=100)
    await insert_result_at(db, target.id, previous + timedelta(minutes=2), is_up=True, ms=300)
    await insert_result_at(db, target.id, previous + timedelta(minutes=3), is_up=False, ms=10000)
    # Bucket yang semua ceknya gagal.
    await insert_result_at(db, target.id, older + timedelta(minutes=1), is_up=False, ms=10000)

    async with db() as session:
        history = await service.response_history(session, target.id)
        recent = await service.recent_checks(session, target.id, limit=2)
    by_start = {bucket.start: bucket for bucket in history}

    mixed = by_start[previous]
    assert (mixed.total, mixed.up, mixed.avg_ms, mixed.max_ms) == (3, 2, 200.0, 300)
    assert mixed.is_down is True

    failed = by_start[older]
    assert (failed.total, failed.up, failed.avg_ms, failed.max_ms) == (1, 0, None, None)

    # Terbaru lebih dulu.
    assert [check.response_time_ms for check in recent] == [10000, 300]


async def test_active_targets_are_sorted_case_insensitively(db):
    await make_target(db, name="website")
    await make_target(db, name="API")
    await make_target(db, name="dijeda", is_active=False)
    async with db() as session:
        names = [target.name for target in await service.active_targets(session)]
    assert names == ["API", "website"]


async def test_deleting_target_removes_its_history(db):
    target = await make_target(db)
    await service.record_check(db, target, DOWN)
    async with db() as session, session.begin():
        await session.delete(await session.get(Target, target.id))
    assert await count(db, CheckResult) == 0
    assert await count(db, Incident) == 0
    assert await count(db, CheckStats) == 0


async def test_name_must_be_unique_ignoring_case(db):
    await make_target(db, name="API")
    with pytest.raises(IntegrityError, match="uq_targets_name"):
        await make_target(db, name="api")
