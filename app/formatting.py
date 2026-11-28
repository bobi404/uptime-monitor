"""Format teks yang dipakai bersama oleh worker (notifikasi) dan template."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

# Nama bulan singkat dalam bahasa Indonesia (strftime memakai locale sistem).
MONTHS = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")


def format_duration(delta: timedelta) -> str:
    """Durasi ringkas: "45 detik", "2 menit 5 detik", "1 jam 3 menit", "2 hari 1 jam"."""
    total = max(0, int(delta.total_seconds()))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days} hari")
    if hours:
        parts.append(f"{hours} jam")
    if minutes:
        parts.append(f"{minutes} menit")
    # Detik hanya ditampilkan bila durasinya di bawah satu jam dan bukan nol.
    if not parts or (not (days or hours) and seconds):
        parts.append(f"{seconds} detik")
    return " ".join(parts)


def format_ago(moment: datetime) -> str:
    """Waktu relatif untuk "terakhir dicek": "baru saja", "3 menit lalu", dst."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    total = int((datetime.now(UTC) - moment).total_seconds())
    if total < 5:
        return "baru saja"
    if total < 60:
        return f"{total} detik lalu"
    if total < 3600:
        return f"{total // 60} menit lalu"
    if total < 86400:
        return f"{total // 3600} jam lalu"
    return f"{total // 86400} hari lalu"


def format_datetime(value: datetime) -> str:
    """Waktu absolut dalam UTC, misalnya "27 Nov 2026 09:20:29 UTC"."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC)
    return f"{value.day} {MONTHS[value.month - 1]} {value.year} {value:%H:%M:%S} UTC"
