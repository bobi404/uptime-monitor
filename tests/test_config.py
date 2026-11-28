"""Test konfigurasi, keamanan sesi, utilitas format, logging, dan label rute."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from app.config import Settings, get_settings
from app.formatting import format_ago, format_datetime, format_duration
from app.logging_setup import JsonFormatter, setup_logging
from app.middleware import route_pattern
from app.security import LoginThrottle, session_marker, verify_credentials
from tests.conftest import make_settings

REQUIRED = ("DATABASE_URL", "ADMIN_USERNAME", "ADMIN_PASSWORD", "SECRET_KEY")


# ------------------------------------------------------------------ konfigurasi


def test_defaults():
    settings = make_settings()
    assert settings.site_name == "Uptime Monitor"
    assert settings.log_level == "INFO"
    assert settings.session_ttl_hours == 12
    assert settings.session_cookie_secure is False
    assert settings.max_targets == 20
    assert settings.check_concurrency == 5
    assert settings.retention_days == 30
    assert settings.allow_private_networks is True  # nilai test; bawaan aplikasi false
    assert settings.notify_telegram_bot_token is None
    assert settings.notify_discord_webhook_url is None


def test_database_url_accepts_common_postgres_schemes():
    settings = make_settings(database_url=SecretStr("postgres://u:p@db:5432/app?sslmode=require"))
    assert (
        settings.database_url.get_secret_value()
        == "postgresql+psycopg://u:p@db:5432/app?sslmode=require"
    )
    assert settings.database_url_masked == "postgresql+psycopg://u:***@db:5432/app?sslmode=require"


@pytest.mark.parametrize(
    "url",
    [
        "mysql://u:p@h/db",
        "sqlite:///x.db",
        "postgresql+psycopg://u:p@h",  # tanpa nama database
        "postgresql+psycopg:///db",  # tanpa host
    ],
)
def test_invalid_database_url_is_rejected(url):
    with pytest.raises(ValidationError):
        make_settings(database_url=SecretStr(url))


def test_secret_values_never_appear_in_repr():
    settings = make_settings(
        admin_password=SecretStr("password-rahasia"),
        secret_key=SecretStr("kunci-rahasia" * 4),
    )
    for rendered in (repr(settings), str(settings)):
        assert "password-rahasia" not in rendered
        assert "kunci-rahasia" not in rendered
        assert "uptime_test" in rendered or "SecretStr" in rendered


@pytest.mark.parametrize(
    "field, value",
    [
        ("session_ttl_hours", 0),
        ("check_concurrency", 0),
        ("max_targets", 0),
        ("retention_days", -1),
        ("log_level", "SEDIH"),
        ("site_name", ""),
    ],
)
def test_out_of_range_settings_are_rejected(field, value):
    with pytest.raises(ValidationError):
        make_settings(**{field: value})


def test_log_level_is_case_insensitive():
    assert make_settings(log_level="debug").log_level == "DEBUG"


def test_missing_settings_fail_with_a_clear_message(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # tanpa file .env
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as excinfo:
            get_settings()
    finally:
        get_settings.cache_clear()
    message = str(excinfo.value)
    assert "Konfigurasi tidak valid" in message
    for name in REQUIRED:
        assert name in message


def test_invalid_settings_do_not_print_secret_values(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:PASSWORD-RAHASIA@host/db")
    monkeypatch.setenv("ADMIN_USERNAME", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "PASSWORD-RAHASIA")
    monkeypatch.setenv("SECRET_KEY", "pendek")  # terlalu pendek
    get_settings.cache_clear()
    try:
        with pytest.raises(SystemExit) as excinfo:
            get_settings()
    finally:
        get_settings.cache_clear()
    message = str(excinfo.value)
    assert "SECRET_KEY" in message
    assert "PASSWORD-RAHASIA" not in message


def test_environment_variables_override_dotenv(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "ADMIN_USERNAME=darifile\nSITE_NAME=Dari File\n", encoding="utf-8"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ADMIN_USERNAME", "darienv")
    settings = Settings(**_required())
    assert settings.admin_username == "darienv"  # environment variable menang
    assert settings.site_name == "Dari File"  # nilai lain tetap dibaca dari .env

    monkeypatch.delenv("ADMIN_USERNAME")
    assert Settings(**_required()).admin_username == "darifile"


def test_empty_environment_variable_counts_as_unset(monkeypatch):
    monkeypatch.setenv("NOTIFY_DISCORD_WEBHOOK_URL", "")
    settings = make_settings(notify_discord_webhook_url=None)
    assert settings.notify_discord_webhook_url is None


def test_production_defaults_are_safe():
    from app.config import Settings as AppSettings

    assert AppSettings.model_fields["allow_private_networks"].default is False
    assert AppSettings.model_fields["session_cookie_secure"].default is False


def _required() -> dict[str, object]:
    return {
        "database_url": SecretStr("postgresql+psycopg://u:p@h/db"),
        "admin_password": SecretStr("password"),
        "secret_key": SecretStr("k" * 48),
    }


# ------------------------------------------------------------------- keamanan


def test_session_marker_changes_when_credentials_change():
    first = session_marker(make_settings())
    assert first == session_marker(make_settings())
    assert first != session_marker(make_settings(admin_password=SecretStr("password-lain")))
    assert first != session_marker(make_settings(admin_username="lain"))


def test_verify_credentials():
    settings = make_settings()
    assert verify_credentials(settings, "admin", "kata-sandi-untuk-test") is True
    assert verify_credentials(settings, "admin", "kata-sandi-untuk-tes") is False
    assert verify_credentials(settings, "Admin", "kata-sandi-untuk-test") is False
    assert verify_credentials(settings, "admin", "kata-sandi-untuk-test ") is False


def test_login_throttle_blocks_after_too_many_failures(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr("app.security.time.monotonic", lambda: clock["now"])
    throttle = LoginThrottle(max_failures=3, window_seconds=60)

    for _ in range(3):
        assert throttle.retry_after("1.1.1.1") == 0
        throttle.record_failure("1.1.1.1")
    assert throttle.retry_after("1.1.1.1") == 61
    assert throttle.retry_after("2.2.2.2") == 0  # alamat lain tidak terpengaruh

    clock["now"] += 61
    assert throttle.retry_after("1.1.1.1") == 0

    throttle.record_failure("1.1.1.1")
    throttle.reset("1.1.1.1")
    assert throttle.retry_after("1.1.1.1") == 0


def test_login_throttle_memory_stays_bounded():
    """Alamat IP yang berbeda-beda tidak bisa membuat catatan tumbuh tanpa batas."""
    throttle = LoginThrottle(max_failures=2, window_seconds=60)
    for index in range(10_050):
        throttle.record_failure(f"10.{index // 250}.{index % 250}.1")
    assert len(throttle._failures) <= 10_000


# --------------------------------------------------------- utilitas & logging


@pytest.mark.parametrize(
    "delta, expected",
    [
        (timedelta(seconds=0), "0 detik"),
        (timedelta(seconds=45), "45 detik"),
        (timedelta(minutes=2, seconds=5), "2 menit 5 detik"),
        (timedelta(minutes=35), "35 menit"),
        (timedelta(hours=1, minutes=3), "1 jam 3 menit"),
        (timedelta(days=2, hours=1), "2 hari 1 jam"),
        (timedelta(days=3), "3 hari"),
    ],
)
def test_format_duration(delta, expected):
    assert format_duration(delta) == expected


def test_format_ago():
    now = datetime.now(UTC)
    assert format_ago(now) == "baru saja"
    assert format_ago(now - timedelta(seconds=30)) == "30 detik lalu"
    assert format_ago(now - timedelta(minutes=4)) == "4 menit lalu"
    assert format_ago(now - timedelta(hours=3)) == "3 jam lalu"
    assert format_ago(now - timedelta(days=2)) == "2 hari lalu"


def test_format_datetime_is_always_utc():
    assert (
        format_datetime(datetime(2026, 11, 27, 9, 5, 3, tzinfo=UTC)) == "27 Nov 2026 09:05:03 UTC"
    )
    assert format_datetime(datetime(2026, 1, 1, 23, 0)) == "1 Jan 2026 23:00:00 UTC"


def test_json_log_contains_extra_fields():
    record = logging.LogRecord("app.test", logging.WARNING, "path.py", 1, "Target DOWN", None, None)
    record.target = "API Utama"
    record.status_code = None
    formatted = json.loads(JsonFormatter().format(record))
    assert formatted["level"] == "WARNING"
    assert formatted["logger"] == "app.test"
    assert formatted["message"] == "Target DOWN"
    assert formatted["target"] == "API Utama"
    assert formatted["status_code"] is None
    assert formatted["time"].endswith("Z")


def test_json_log_includes_traceback_for_exceptions():
    try:
        raise ValueError("contoh")
    except ValueError:
        record = logging.LogRecord(
            "app.test", logging.ERROR, "path.py", 1, "gagal", None, sys.exc_info()
        )
    formatted = json.loads(JsonFormatter().format(record))
    assert "ValueError: contoh" in formatted["exc_info"]


def test_setup_logging_is_idempotent_and_keeps_other_handlers():
    root = logging.getLogger()
    before, level_before = list(root.handlers), root.level
    try:
        setup_logging("INFO")
        setup_logging("DEBUG")
        json_handlers = [h for h in root.handlers if getattr(h, "name", None) == "uptime-json"]
        assert len(json_handlers) == 1
        assert root.level == logging.DEBUG
        assert all(handler in root.handlers for handler in before)
        # Log pihak ketiga yang ramai dibatasi ke peringatan.
        assert logging.getLogger("httpx").level == logging.WARNING
    finally:
        for handler in [h for h in root.handlers if getattr(h, "name", None) == "uptime-json"]:
            root.removeHandler(handler)
            handler.close()
        root.setLevel(level_before)


def test_uvicorn_access_log_becomes_structured_fields():
    formatter = JsonFormatter()
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "protocol.py",
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "GET", "/health", "1.1", 200),
        None,
    )
    formatted = json.loads(formatter.format(record))
    assert formatted["message"] == "GET /health 200"
    assert (formatted["method"], formatted["path"], formatted["status"]) == ("GET", "/health", 200)
    assert formatted["client"] == "127.0.0.1:1"


def test_route_pattern_uses_mount_root_path_for_static_files():
    class Route:
        path = "/targets/{target_id}"

    assert route_pattern({"route": Route()}) == "/targets/{target_id}"
    assert route_pattern({"root_path": "/static", "app_root_path": ""}) == "/static"
    assert route_pattern({"root_path": "/prefix", "app_root_path": "/prefix"}) == "unmatched"
    assert route_pattern({}) == "unmatched"
