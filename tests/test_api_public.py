"""Test bagian publik: halaman status dan detail, badge, health, metrics, header keamanan."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy.exc import SQLAlchemyError

from app import service
from app.checker import CheckOutcome
from app.models import CheckResult, Target
from tests.conftest import make_settings, make_target, plain

DOWN = CheckOutcome(False, None, 60, "Tidak bisa terhubung")
METRIC_TYPES = {
    "monitor_target_up": "gauge",
    "monitor_check_total": "counter",
    "monitor_check_duration_seconds": "histogram",
    "http_requests_total": "counter",
    "http_request_duration_seconds": "histogram",
}


async def seed(factory, name: str, results: list[CheckOutcome], **fields) -> int:
    target = await make_target(factory, name=name, **fields)
    for outcome in results:
        await service.record_check(factory, target, outcome)
    return target.id


async def metrics_text(client) -> str:
    response = await client.get("/metrics")
    assert response.status_code == 200
    return response.text


# ----------------------------------------------------------- halaman status


async def test_status_page_without_targets(client):
    response = await client.get("/")
    assert response.status_code == 200
    assert "Belum ada target yang dipantau." in response.text


async def test_status_page_lists_targets_and_incidents(client, db):
    up_id = await seed(db, "API Utama", [CheckOutcome(True, 200, 100, None)] * 3)
    await seed(db, "Situs Web", [DOWN, DOWN])
    await seed(db, "Dijeda", [DOWN], is_active=False)

    html = plain((await client.get("/")).text)
    assert "1 dari 2 target sedang DOWN" in html
    assert "API Utama" in html and "Situs Web" in html
    assert "Dijeda" not in html  # target yang dijeda tidak ditampilkan
    assert "100.00%" in html and "0.00%" in html
    assert "100 ms" in html
    assert f'href="/targets/{up_id}"' in html
    assert "Insiden terakhir" in html
    assert "masih berlangsung" in html
    # Status selalu ditulis sebagai teks, bukan hanya warna.
    assert ">UP</span>" in html and ">DOWN</span>" in html


async def test_status_page_hides_target_urls(client, db):
    """URL target hanya ada di halaman admin; bisa berisi token di query string."""
    await seed(
        db, "API", [CheckOutcome(True, 200, 100, None)], url="http://127.0.0.1:9/?token=rahasia"
    )
    html = plain((await client.get("/")).text)
    assert "token=rahasia" not in html


async def test_status_fragment_for_polling(client, db):
    await seed(db, "API Utama", [CheckOutcome(True, 200, 100, None)])
    response = await client.get("/partials/status", headers={"HX-Request": "true"})
    assert response.status_code == 200
    # Fragmennya harus membawa atribut polling sendiri, karena elemen ini yang ditukar.
    assert 'hx-get="/partials/status"' in response.text
    assert "API Utama" in response.text
    assert "<html" not in response.text


async def test_stale_results_are_flagged(client, db):
    """Hasil terakhir yang melewati jadwalnya tidak ditampilkan sebagai UP."""
    target = await make_target(db, name="API", interval_seconds=30, timeout_seconds=5)
    async with db() as session, session.begin():
        session.add(
            CheckResult(
                target_id=target.id,
                checked_at=datetime.now(UTC) - timedelta(minutes=10),
                is_up=True,
                status_code=200,
                response_time_ms=100,
            )
        )
    html = plain((await client.get("/")).text)
    assert "DATA LAMA" in html
    assert "Belum ada hasil pengecekan terkini" in html
    assert "status--up" not in html
    assert "Semua target berjalan normal" not in html


async def test_fresh_result_is_shown_as_up(client, db):
    await seed(db, "API", [CheckOutcome(True, 200, 100, None)])
    html = plain((await client.get("/")).text)
    assert "Semua target berjalan normal" in html
    assert "status--up" in html and "DATA LAMA" not in html


# --------------------------------------------------------------- halaman detail


async def test_detail_page_shows_chart_incidents_and_history(client, db):
    now = datetime.now(UTC)
    target = await make_target(db, name="API Utama")
    await service.record_check(db, target, DOWN)
    await service.record_check(db, target, CheckOutcome(True, 200, 120, None))
    async with db() as session, session.begin():
        for minutes_ago, ms in ((1, 80), (2, 300)):
            session.add(
                CheckResult(
                    target_id=target.id,
                    checked_at=service.bucket_start(now)
                    - service.HISTORY_BUCKET
                    + timedelta(minutes=minutes_ago),
                    is_up=True,
                    status_code=200,
                    response_time_ms=ms,
                )
            )

    response = await client.get(f"/targets/{target.id}")
    assert response.status_code == 200
    markup = response.text
    html = plain(markup)
    assert "API Utama" in html and "24 jam terakhir" in html
    # Dua bucket berisi data: bucket penuh sebelumnya dan bucket sekarang.
    assert markup.count('class="chart__slot"') == 2
    assert 'class="chart__avail is-down"' in markup  # bucket dengan cek gagal
    assert "Insiden" in html and "Riwayat cek terakhir" in html
    assert "Data grafik sebagai tabel (144 baris)" in html
    assert 'role="img"' in markup and "<desc" in markup


async def test_detail_page_without_results(client, db):
    target = await make_target(db, name="API")
    response = await client.get(f"/targets/{target.id}")
    assert response.status_code == 200
    assert "BELUM DICEK" in response.text
    assert 'class="chart__slot"' not in response.text


async def test_detail_page_escapes_target_name(client, db):
    target = await make_target(db, name="<script>alert(1)</script>")
    response = await client.get(f"/targets/{target.id}")
    assert "<script>alert(1)</script>" not in response.text
    assert "&lt;script&gt;" in response.text


async def test_detail_hides_inactive_and_unknown_targets(client, db):
    inactive = await make_target(db, name="Dijeda", is_active=False)
    for target_id in (inactive, 999999):
        response = await client.get(f"/targets/{target_id}")
        assert response.status_code == 404
        assert "Halaman tidak ditemukan" in response.text


async def test_invalid_target_id_is_404(client):
    response = await client.get("/targets/bukan-angka")
    assert response.status_code == 404
    assert "application/json" not in response.headers.get("content-type", "")


async def test_method_not_allowed(client):
    response = await client.post("/", data={})
    assert response.status_code == 405


# ----------------------------------------------------------------------- badge


async def test_badge_reflects_status(client, db):
    up = await seed(db, "API", [CheckOutcome(True, 200, 100, None)])
    down = await seed(db, "Web", [DOWN])
    unknown = (await make_target(db, name="Baru")).id
    for target_id, label in ((up, ">UP<"), (down, ">DOWN<"), (unknown, ">UNKNOWN<")):
        response = await client.get(f"/targets/{target_id}/badge.svg")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        assert label in response.text
    badge = (await client.get(f"/targets/{up}/badge.svg")).text
    assert "100.00%" in badge and badge.startswith("<svg")


async def test_badge_escapes_name_and_hides_inactive(client, db):
    target = await make_target(db, name="<b>&")
    badge = (await client.get(f"/targets/{target.id}/badge.svg")).text
    assert "<b>" not in badge and "&lt;b&gt;&amp;" in badge
    async with db() as session, session.begin():
        (await session.get(Target, target.id)).is_active = False
    assert (await client.get(f"/targets/{target.id}/badge.svg")).status_code == 404


# ---------------------------------------------------------------------- health


async def test_health_is_ok(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_health_reports_database_failure(app_factory):
    unreachable = "postgresql+psycopg://user:password-rahasia@127.0.0.1:1/tidak_ada"
    async with app_factory(make_settings(database_url=SecretStr(unreachable))) as client:
        response = await client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"status": "error", "database": "unreachable"}
    assert "password-rahasia" not in response.text


# --------------------------------------------------------------------- metrics


async def test_metrics_exposition_format(client):
    response = await client.get("/metrics")
    assert response.status_code == 200
    # Format teks 0.0.4: kompatibel dengan semua versi Prometheus.
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = response.text
    for name, metric_type in METRIC_TYPES.items():
        assert f"# TYPE {name} {metric_type}" in text, name
        assert f"# HELP {name} " in text, name
    # Belum ada target: keluarga monitor_* sah tanpa deret, hanya HELP dan TYPE.
    assert "monitor_target_up{" not in text


async def test_every_metric_has_samples_once_a_target_exists(client, db):
    """Begitu ada target dan request, kelima metrics punya deret (histogram lewat _count)."""
    await seed(db, "API", [CheckOutcome(True, 200, 100, None)])
    await client.get("/health")
    lines = (await metrics_text(client)).splitlines()
    for name in METRIC_TYPES:
        sample = f"{name}_count" if METRIC_TYPES[name] == "histogram" else name
        assert any(line.startswith(sample + "{") for line in lines), name


async def test_metrics_reflect_recorded_checks(client, db):
    await seed(
        db,
        "API",
        [
            CheckOutcome(True, 200, 80, None),
            CheckOutcome(True, 200, 120, None),
            CheckOutcome(False, None, 300, "gagal"),
        ],
    )
    await seed(db, "Dijeda", [CheckOutcome(True, 200, 80, None)], is_active=False)

    text = await metrics_text(client)
    assert 'monitor_target_up{target="API"} 0.0' in text  # hasil terakhir DOWN
    assert 'monitor_check_total{result="up",target="API"} 2.0' in text
    assert 'monitor_check_total{result="down",target="API"} 1.0' in text
    assert 'monitor_check_duration_seconds_count{target="API"} 3.0' in text
    assert 'monitor_check_duration_seconds_sum{target="API"} 0.5' in text
    # Bucket kumulatif: 0.1 detik -> 1, 0.25 detik -> 2, +Inf -> 3.
    assert 'monitor_check_duration_seconds_bucket{le="0.1",target="API"} 1.0' in text
    assert 'monitor_check_duration_seconds_bucket{le="0.25",target="API"} 2.0' in text
    assert 'monitor_check_duration_seconds_bucket{le="+Inf",target="API"} 3.0' in text
    # Target yang dijeda tidak menghasilkan deret metrics.
    assert 'target="Dijeda"' not in text


async def test_http_metrics_use_route_pattern_as_label(client):
    await client.get("/health")
    await client.get("/targets/12345")
    await client.get("/static/app.css")
    await client.get("/tidak-ada")

    text = await metrics_text(client)
    assert 'http_requests_total{method="GET",path="/health",status="200"}' in text
    assert 'path="/targets/{target_id}",status="404"' in text
    assert 'path="/static",status="200"' in text
    # Path yang tidak cocok dengan rute mana pun tidak boleh jadi label baru.
    assert 'path="/tidak-ada"' not in text
    assert 'path="/targets/12345"' not in text
    assert 'http_requests_total{method="GET",path="unmatched",status="404"}' in text
    assert 'http_request_duration_seconds_count{path="/health"}' in text


async def test_metrics_scrape_fails_when_database_is_down(app_factory):
    unreachable = "postgresql+psycopg://user:x@127.0.0.1:1/tidak_ada"
    async with app_factory(make_settings(database_url=SecretStr(unreachable))) as client:
        with pytest.raises(SQLAlchemyError):
            await client.get("/metrics")


# ------------------------------------------------------- keamanan & halaman error


async def test_security_headers_on_every_response(client):
    paths = ["/", "/login", "/tidak-ada", "/health", "/static/app.css"]
    for path in paths:
        response = await client.get(path)
        assert response.headers["x-content-type-options"] == "nosniff", path
        assert response.headers["x-frame-options"] == "DENY", path
        assert "default-src 'self'" in response.headers["content-security-policy"], path
        assert "unsafe-inline" not in response.headers["content-security-policy"], path
        # Tidak ada script/style inline, jadi CSP ketat tidak merusak halaman.
        if "text/html" in response.headers.get("content-type", ""):
            assert "<style" not in response.text and "<script>" not in response.text, path
            assert 'style="' not in response.text, path
    assert (await client.get("/")).headers["cache-control"] == "no-store"
    assert (await client.get("/static/app.css")).headers["cache-control"] == "no-cache"


async def test_static_assets_are_served(client):
    for path, media_type in [
        ("/static/app.css", "text/css"),
        ("/static/app.js", "text/javascript"),
        ("/static/vendor/htmx.min.js", "text/javascript"),
    ]:
        response = await client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(media_type)


async def test_api_docs_are_disabled(client):
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status_code == 404


async def test_unexpected_error_returns_generic_page(app_factory, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("detail-rahasia-dari-database")

    monkeypatch.setattr("app.main.status_rows", broken)
    async with app_factory(make_settings(), raise_app_exceptions=False) as client:
        response = await client.get("/")
    assert response.status_code == 500
    assert "Terjadi kesalahan" in response.text
    assert "detail-rahasia" not in response.text
    assert response.headers["x-content-type-options"] == "nosniff"


async def test_login_page_renders(client):
    response = await client.get("/login")
    assert response.status_code == 200
    assert 'action="/login"' in response.text and 'name="password"' in response.text


async def test_metrics_expose_last_check_timestamp(client, db):
    """Bila worker mati, alert bisa memakai time() - monitor_last_check_timestamp_seconds."""
    before = datetime.now(UTC).timestamp()
    await seed(db, "API", [CheckOutcome(True, 200, 100, None)])
    text = await metrics_text(client)
    assert "# HELP monitor_last_check_timestamp_seconds " in text
    assert "# TYPE monitor_last_check_timestamp_seconds gauge" in text
    [line] = [
        line
        for line in text.splitlines()
        if line.startswith("monitor_last_check_timestamp_seconds")
    ]
    value = float(line.rsplit(" ", 1)[1])
    assert before - 1 <= value <= datetime.now(UTC).timestamp() + 1


async def test_metrics_without_checks_have_no_timestamp(client):
    text = await metrics_text(client)
    assert "monitor_last_check_timestamp_seconds{" not in text
    assert not any(
        line.startswith("monitor_last_check_timestamp_seconds ") for line in text.splitlines()
    )


# ---------------------------------------------------- muat ulang otomatis (HTMX)


async def test_status_page_polls_at_the_configured_interval(client, db):
    """htmx membaca `every 30s`. Tulisan `every 30 seconds` diartikannya sebagai 30 MILIdetik,
    sehingga halaman memuat ulang dirinya belasan kali per detik dan berkedip."""
    await seed(db, "API", [CheckOutcome(True, 200, 100, None)])
    for path in ("/", "/partials/status"):
        html = (await client.get(path)).text
        assert 'hx-trigger="every 30s"' in html, path
        # Elemen yang memuat ulang dirinya sendiri diganti, jadi atributnya harus ikut kembali.
        assert 'hx-get="/partials/status"' in html and 'hx-swap="outerHTML"' in html, path


async def test_every_htmx_polling_interval_has_a_unit(client, db):
    html = (await client.get("/")).text
    triggers = re.findall(r'hx-trigger="([^"]+)"', html)
    assert triggers, "tidak ada elemen yang memuat ulang otomatis"
    for value in triggers:
        assert re.fullmatch(r"every \d+(ms|s|m)", value), value


async def test_background_refresh_does_not_dim_the_page(client):
    """Efek redup hanya untuk tombol aksi. Kalau berlaku ke elemen apa pun yang sedang
    request, blok status akan berkedip setiap kali memuat ulang."""
    css = (await client.get("/static/app.css")).text
    assert not re.search(r"(?m)^\.htmx-request\s*\{", css), "aturan .htmx-request tanpa batas"
    assert re.search(r"(?m)^\.btn\.htmx-request\s*,", css)
