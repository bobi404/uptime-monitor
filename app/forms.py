"""Validasi input form target. Dipakai sama saat menambah dan mengubah target."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from app.checker import InvalidUrl, parse_url
from app.models import MIN_INTERVAL_SECONDS, Target

NAME_MAX_LENGTH = 100
URL_MAX_LENGTH = 2048
MAX_INTERVAL_SECONDS = 86400
MAX_TIMEOUT_SECONDS = 300

# Nilai awal formulir "Tambah target".
DEFAULTS: dict[str, str] = {
    "name": "",
    "url": "",
    "interval_seconds": "60",
    "timeout_seconds": "10",
    "expected_status": "200",
    "is_active": "on",
}


@dataclass(slots=True)
class TargetValues:
    name: str
    url: str
    interval_seconds: int
    timeout_seconds: int
    expected_status: int
    is_active: bool


def _parse_int(form: Mapping[str, object], field: str, errors: dict[str, str]) -> int | None:
    raw = str(form.get(field) or "").strip()
    if not raw:
        errors[field] = "Wajib diisi."
        return None
    try:
        return int(raw)
    except ValueError:
        errors[field] = "Harus berupa angka bulat."
        return None


def parse_target_form(form: Mapping[str, object]) -> tuple[TargetValues | None, dict[str, str]]:
    """Validasi input form.

    Mengembalikan `(TargetValues, {})` bila valid, atau `(None, {nama_field: pesan})`.
    """
    errors: dict[str, str] = {}

    name = str(form.get("name") or "").strip()
    if not name:
        errors["name"] = "Nama wajib diisi."
    elif len(name) > NAME_MAX_LENGTH:
        errors["name"] = f"Nama maksimal {NAME_MAX_LENGTH} karakter."

    url = str(form.get("url") or "").strip()
    if not url:
        errors["url"] = "URL wajib diisi."
    elif len(url) > URL_MAX_LENGTH:
        errors["url"] = f"URL terlalu panjang (maksimal {URL_MAX_LENGTH} karakter)."
    else:
        try:
            parse_url(url)
        except InvalidUrl as exc:
            errors["url"] = str(exc)

    interval = _parse_int(form, "interval_seconds", errors)
    if interval is not None and not MIN_INTERVAL_SECONDS <= interval <= MAX_INTERVAL_SECONDS:
        errors["interval_seconds"] = (
            f"Interval minimal {MIN_INTERVAL_SECONDS} detik, maksimal {MAX_INTERVAL_SECONDS} detik."
        )

    timeout = _parse_int(form, "timeout_seconds", errors)
    if timeout is not None and not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        errors["timeout_seconds"] = (
            f"Timeout minimal 1 detik, maksimal {MAX_TIMEOUT_SECONDS} detik."
        )
    elif timeout is not None and interval is not None and timeout > interval:
        errors["timeout_seconds"] = "Timeout tidak boleh lebih besar dari interval."

    expected_status = _parse_int(form, "expected_status", errors)
    if expected_status is not None and not 100 <= expected_status <= 599:
        errors["expected_status"] = "Kode status harus antara 100 dan 599."

    if errors or interval is None or timeout is None or expected_status is None:
        return None, errors

    # Checkbox "aktif" hanya dikirim bila dicentang.
    is_active = form.get("is_active") == "on"
    return (
        TargetValues(
            name=name,
            url=url,
            interval_seconds=interval,
            timeout_seconds=timeout,
            expected_status=expected_status,
            is_active=is_active,
        ),
        {},
    )


def target_to_form(target: Target) -> dict[str, str]:
    """Isi formulir ubah dari nilai target yang sekarang."""
    values = {
        "name": target.name,
        "url": target.url,
        "interval_seconds": str(target.interval_seconds),
        "timeout_seconds": str(target.timeout_seconds),
        "expected_status": str(target.expected_status),
    }
    if target.is_active:
        values["is_active"] = "on"
    return values
