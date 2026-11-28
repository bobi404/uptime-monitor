"""Test worker: penjadwalan, pencatatan hasil, notifikasi, dan berhenti rapi (SIGTERM)."""

from __future__ import annotations

import asyncio
import json
import os
import select
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func
from sqlalchemy import select as sa_select

from app.checker import CheckOutcome
from app.db import create_single_connection_engine
from app.models import CheckResult, Incident
from app.notifier import Notifier
from app.service import Transition
from app.worker import Worker, build_message, try_acquire_leader_lock
from tests.conftest import ROOT, TEST_DATABASE_URL, StubServer, eventually, make_target

DOWN = CheckOutcome(False, None, 3000, "Timeout setelah 3 detik")
UP = CheckOutcome(True, 200, 120, None)


def make_worker(factory, client, notifier, **options) -> Worker:
    values = {"concurrency": 2, "allow_private": False, "retention_days": 30}
    values.update(options)
    return Worker(factory, client, notifier, **values)


def webhook_notifier(client, stub: StubServer) -> Notifier:
    return Notifier(client, discord_webhook_url=SecretStr(stub.url + "/hook"))


async def results_count(factory, target_id: int) -> int:
    async with factory() as session:
        statement = (
            sa_select(func.count())
            .select_from(CheckResult)
            .where(CheckResult.target_id == target_id)
        )
        return await session.scalar(statement)


async def incident_for(factory, target_id: int) -> Incident | None:
    async with factory() as session:
        statement = sa_select(Incident).where(Incident.target_id == target_id)
        return await session.scalar(statement)


def webhook_messages(stub: StubServer) -> list[str]:
    return [json.loads(body)["content"] for _, path, _, body in stub.hits if path == "/hook"]


# ------------------------------------------------------------------ pesan


def test_down_message_describes_the_failure():
    started = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
    message = build_message("API Utama", DOWN, Transition("down", started_at=started))
    assert message.startswith("🔴 DOWN: API Utama\nTimeout setelah 3 detik\nWaktu: ")
    assert message.endswith(" UTC")


def test_down_message_falls_back_to_status_code():
    outcome = CheckOutcome(False, 503, 20, None)
    message = build_message("API", outcome, Transition("down", started_at=datetime.now(UTC)))
    assert "\nStatus 503\n" in message


def test_up_message_includes_outage_duration():
    started = datetime.now(UTC) - timedelta(minutes=5, seconds=3)
    transition = Transition("up", started_at=started, resolved_at=datetime.now(UTC))
    message = build_message("API Utama", UP, transition)
    assert message.startswith("🟢 PULIH: API Utama\nMati selama 5 menit 3 detik\nWaktu: ")


# --------------------------------------------------------------- penjadwalan


async def test_tick_schedules_due_targets_once(db, monkeypatch):
    target = await make_target(db, name="API")
    await make_target(db, name="Dijeda", is_active=False)
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, Notifier(client))
    scheduled: list[int] = []

    async def record(target):
        scheduled.append(target.id)

    monkeypatch.setattr(worker, "check_target", record)

    await worker.tick()
    await asyncio.sleep(0)  # biarkan task yang dijadwalkan berjalan
    assert scheduled == [target.id]

    # Belum waktunya lagi: interval belum terlewati.
    await worker.tick()
    assert scheduled == [target.id]

    # Jadwal yang sudah terlewat dijalankan lagi.
    worker.next_run[target.id] = time.monotonic() - 1
    await worker.tick()
    await asyncio.sleep(0)
    assert scheduled == [target.id, target.id]


async def test_tick_does_not_reschedule_target_in_flight(db, monkeypatch):
    target = await make_target(db, name="API")
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, Notifier(client))

    async def never_finishes(*args, **kwargs):
        await asyncio.Event().wait()

    # Penundaan terjadi di dalam pengecekan, sehingga pembukuan in_flight yang asli ikut diuji.
    monkeypatch.setattr("app.worker.check", never_finishes)
    await worker.tick()
    await asyncio.sleep(0)
    assert target.id in worker.in_flight

    worker.next_run[target.id] = time.monotonic() - 1
    await worker.tick()
    await asyncio.sleep(0)
    assert len(worker.tasks) == 1  # tidak ada task kedua untuk target yang sama
    for task in worker.tasks:
        task.cancel()
    await asyncio.gather(*worker.tasks, return_exceptions=True)


async def test_tick_survives_database_error(db):
    """Kegagalan membaca daftar target boleh melempar exception; `run()` yang menanganinya."""
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, Notifier(client))

    def unavailable():
        raise ConnectionError("database tidak bisa dijangkau")

    factory = worker.session_factory
    worker.session_factory = unavailable  # type: ignore[assignment]
    with pytest.raises(ConnectionError):
        await worker.tick()
    worker.session_factory = factory
    await worker.tick()  # pulih tanpa perlu membuat worker baru


# ---------------------------------------------------- mencatat & memberi tahu


async def test_check_is_recorded_and_notified_once_per_change(db, stub):
    stub.status = 503
    target = await make_target(db, name="API", url=stub.url + "/health")
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, webhook_notifier(client, stub), allow_private=True)

        await worker.check_target(target)
        await worker.check_target(target)  # masih down: bukan perubahan
        assert len(webhook_messages(stub)) == 1
        assert webhook_messages(stub)[0].startswith(
            "🔴 DOWN: API\nStatus 503, diharapkan 200\nWaktu: "
        )

        stub.status = 200
        await worker.check_target(target)
        await worker.check_target(target)  # masih up: bukan perubahan

    assert len(webhook_messages(stub)) == 2
    assert webhook_messages(stub)[1].startswith("🟢 PULIH: API\nMati selama ")
    assert await results_count(db, target.id) == 4
    incident = await incident_for(db, target.id)
    assert incident is not None and incident.resolved_at is not None


async def test_no_notification_without_transition(db, stub):
    target = await make_target(db, name="API", url=stub.url)
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, webhook_notifier(client, stub), allow_private=True)
        await worker.check_target(target)
        await worker.check_target(target)
    assert webhook_messages(stub) == []
    assert await incident_for(db, target.id) is None


async def test_private_target_is_blocked_when_disallowed(db, stub):
    target = await make_target(db, name="API", url=stub.url)
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, Notifier(client), allow_private=False)
        await worker.check_target(target)
    assert stub.hits == []  # tidak ada request yang dikirim
    assert await results_count(db, target.id) == 1
    async with db() as session:
        result = await session.scalar(sa_select(CheckResult))
    assert result.is_up is False
    assert result.error_message is not None and result.error_message.startswith("Diblokir")


async def test_run_loop_checks_targets_until_stopped(db, stub):
    target = await make_target(db, name="API", url=stub.url, interval_seconds=30)
    async with httpx.AsyncClient() as client:
        worker = make_worker(db, client, Notifier(client), allow_private=True)
        stop = asyncio.Event()
        loop = asyncio.create_task(worker.run(stop))
        try:
            await eventually(lambda: _at_least_one(db, target.id))
        finally:
            stop.set()
            await asyncio.wait_for(loop, timeout=5)

    async with db() as session:
        result = await session.scalar(sa_select(CheckResult))
    assert result is not None and result.is_up is True
    # Setelah berhenti tidak ada pengecekan baru.
    assert len(stub.hits) == 1


async def _at_least_one(factory, target_id: int) -> bool:
    return await results_count(factory, target_id) >= 1


# ----------------------------------------- satu worker per database & SIGTERM


def start_worker() -> subprocess.Popen:
    """Jalankan worker sebagai proses nyata, dengan log JSON di stdout."""
    env = {
        **os.environ,
        "DATABASE_URL": TEST_DATABASE_URL,
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "password-yang-tidak-boleh-tercetak",
        "SECRET_KEY": "kunci-" + "x" * 40,
        "LOG_LEVEL": "INFO",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "app.worker"],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return process


def read_until(process: subprocess.Popen, message: str, timeout: float = 30) -> list[str]:
    """Baca baris log sampai ada pesan `message`; mengembalikan baris yang sudah dibaca."""
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready, _, _ = select.select([process.stdout], [], [], 1)
        if not ready:
            continue
        line = process.stdout.readline()
        if not line:  # proses sudah keluar
            break
        lines.append(line)
        if message in line:
            return lines
    rest = process.stdout.read()
    raise AssertionError(
        f"Tidak menemukan pesan {message!r} dalam {timeout} detik:\n" + "".join(lines + [rest])
    )


def stop(process: subprocess.Popen) -> str:
    """Hentikan worker dengan SIGTERM dan kembalikan seluruh keluarannya."""
    process.send_signal(signal.SIGTERM)
    rest, _ = process.communicate(timeout=20)
    return rest


async def test_leader_lock_admits_only_one_connection(db):
    engine = create_single_connection_engine(TEST_DATABASE_URL)
    first = await engine.connect()
    second = await engine.connect()
    try:
        assert await try_acquire_leader_lock(first) is True
        assert first.in_transaction() is False  # tidak menggantung sebagai idle in transaction
        assert await try_acquire_leader_lock(second) is False

        await first.close()  # worker pertama berhenti: kunci lepas
        assert await try_acquire_leader_lock(second) is True
    finally:
        await second.close()
        await engine.dispose()


def test_second_worker_refuses_to_run_and_exits_with_error(_schema):
    """Dua worker sekaligus akan mengecek dua kali dan memberi tahu dua kali."""
    first = start_worker()
    second = None
    try:
        read_until(first, "Worker dimulai")
        second = start_worker()
        second.wait(timeout=30)
        assert second.returncode == 1
    finally:
        if second is not None and second.poll() is None:
            second.kill()
        if first.poll() is None:
            first.kill()


def test_worker_logs_json_and_stops_cleanly_on_sigterm(_schema):
    """NFR: log terstruktur ke stdout dan berhenti dengan rapi saat menerima SIGTERM."""
    process = start_worker()
    try:
        started = read_until(process, "Worker dimulai")
        process.send_signal(signal.SIGTERM)
        rest, _ = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()

    assert process.returncode == 0, rest
    output = "".join(started) + rest  # baris pertama sudah dibaca oleh read_until
    records = [json.loads(line) for line in output.splitlines() if line.strip()]
    assert records[0]["message"] == "Worker dimulai"
    assert records[-1]["message"] == "Worker berhenti"
    for record in records:
        assert {"time", "level", "logger", "message"} <= record.keys()
        assert record["logger"] == "app.worker"
        assert record["time"].endswith("Z")
    # Secret tidak boleh muncul di log; URL database tersamar.
    assert "password-yang-tidak-boleh-tercetak" not in output
    assert "uptime:***@localhost" in output


def test_lock_is_released_after_worker_stops(_schema):
    first = start_worker()
    read_until(first, "Worker dimulai")
    stop(first)
    assert first.returncode == 0

    second = start_worker()
    try:
        read_until(second, "Worker dimulai")  # kunci sudah lepas: worker baru boleh jalan
    finally:
        if second.poll() is None:
            second.kill()
