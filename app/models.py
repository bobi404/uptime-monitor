"""Model data (SQLAlchemy 2.0, gaya deklaratif)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, DOUBLE_PRECISION
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MIN_INTERVAL_SECONDS = 30

# Nama constraint dibuat konsisten supaya migrasi Alembic stabil.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Target(Base):
    """Website/API yang dipantau."""

    __tablename__ = "targets"
    __table_args__ = (
        # Nama dipakai sebagai label metrics, jadi harus unik (peka huruf besar/kecil).
        Index("uq_targets_name", text("lower(name)"), unique=True),
        CheckConstraint(f"interval_seconds >= {MIN_INTERVAL_SECONDS}", name="interval_seconds"),
        CheckConstraint(
            "timeout_seconds >= 1 AND timeout_seconds <= interval_seconds", name="timeout"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    url: Mapped[str] = mapped_column(String(2048))
    interval_seconds: Mapped[int]
    timeout_seconds: Mapped[int]
    expected_status: Mapped[int]
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class CheckResult(Base):
    """Satu baris per pengecekan."""

    __tablename__ = "check_results"
    __table_args__ = (
        Index("ix_check_results_target_checked", "target_id", "checked_at"),
        Index("ix_check_results_checked_at", "checked_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    # Pencarian per target dan penghapusan berantai memakai index komposit di __table_args__.
    target_id: Mapped[int] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"))
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_up: Mapped[bool]
    # None bila tidak ada respons HTTP sama sekali (timeout, koneksi gagal, dsb.).
    status_code: Mapped[int | None]
    response_time_ms: Mapped[int]
    error_message: Mapped[str | None] = mapped_column(String(500))


class Incident(Base):
    """Periode target mati. Baris tanpa `resolved_at` berarti masih berlangsung."""

    __tablename__ = "incidents"
    __table_args__ = (
        Index("ix_incidents_target_started", "target_id", "started_at"),
        Index("ix_incidents_started_at", "started_at"),
        # Paling banyak satu insiden terbuka per target.
        Index(
            "uq_incidents_open",
            "target_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    target_id: Mapped[int] = mapped_column(ForeignKey("targets.id", ondelete="CASCADE"))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CheckStats(Base):
    """Penghitung akumulasi per target untuk metrics Prometheus.

    Worker dan app adalah proses yang terpisah, jadi penghitung di memori worker tidak
    terlihat oleh app. Karena itu penghitungnya disimpan di database: app membacanya
    saat /metrics di-scrape. Tabel ini tidak pernah dihapus saat pembersihan data lama,
    sehingga nilainya selalu naik seperti yang diharapkan Prometheus.
    """

    __tablename__ = "check_stats"

    target_id: Mapped[int] = mapped_column(
        ForeignKey("targets.id", ondelete="CASCADE"), primary_key=True
    )
    up_count: Mapped[int] = mapped_column(BigInteger, default=0)
    down_count: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_count: Mapped[int] = mapped_column(BigInteger, default=0)
    duration_sum_ms: Mapped[float] = mapped_column(DOUBLE_PRECISION, default=0.0)
    # Jumlah kumulatif per batas bucket (urut sama dengan DURATION_BUCKETS).
    duration_buckets: Mapped[list[int]] = mapped_column(ARRAY(BigInteger))
