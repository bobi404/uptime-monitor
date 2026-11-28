"""Test halaman admin: login, CSRF, CRUD target, dan validasi."""

from __future__ import annotations

import datetime as dt
import re

from pydantic import SecretStr
from sqlalchemy import select

from app.models import CheckResult, Incident, Target
from tests.conftest import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    HTMX,
    TARGET,
    add_target,
    delete_target,
    get_csrf,
    htmx_headers,
    make_settings,
    make_target,
    plain,
)


async def login(client) -> None:
    response = await client.post(
        "/login", data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert response.status_code == 303


async def target_by_id(db, target_id: int) -> Target | None:
    async with db() as session:
        return await session.get(Target, target_id)


async def all_targets(db) -> list[Target]:
    async with db() as session:
        return list((await session.execute(select(Target))).scalars())


# ----------------------------------------------------------------------- login


async def test_admin_requires_login(client):
    response = await client.get("/admin/targets")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/login")

    # Permintaan HTMX (AJAX) diarahkan lewat header supaya browser ikut pindah halaman.
    response = await client.get("/admin/targets", headers=HTMX)
    assert response.status_code == 401
    assert response.headers["hx-redirect"] == "/login"

    response = await client.post("/admin/targets", data=TARGET, headers=HTMX)
    assert response.status_code == 401


async def test_login_rejects_wrong_credentials(client):
    for username, password in [(ADMIN_USERNAME, "salah"), ("bukan-admin", ADMIN_PASSWORD)]:
        response = await client.post("/login", data={"username": username, "password": password})
        assert response.status_code == 401
        assert "Username atau password salah." in response.text
        assert "uptime_session" not in response.headers.get("set-cookie", "")


async def test_login_and_logout(client):
    await login(client)
    response = await client.get("/admin/targets")
    assert response.status_code == 200
    assert "Kelola target" in response.text
    assert "Keluar" in response.text

    # Halaman login tidak ditampilkan lagi selama masih login.
    assert (await client.get("/login")).status_code == 303

    response = await client.post("/logout", data={"csrf_token": await get_csrf(client)})
    assert response.status_code == 303
    assert response.headers["location"].endswith("/")
    assert (await client.get("/admin/targets")).status_code == 303


async def test_login_is_throttled_after_repeated_failures(client):
    for _ in range(10):
        assert (
            await client.post("/login", data={"username": "admin", "password": "salah"})
        ).status_code == 401
    blocked = await client.post(
        "/login", data={"username": ADMIN_USERNAME, "password": ADMIN_PASSWORD}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0
    assert ADMIN_PASSWORD not in blocked.text


async def test_password_with_special_characters(app_factory):
    special = make_settings(admin_password=SecretStr("päss w0rd&<>\"'"))
    async with app_factory(special) as client:
        wrong = await client.post("/login", data={"username": ADMIN_USERNAME, "password": "x"})
        assert wrong.status_code == 401
        right = await client.post(
            "/login", data={"username": ADMIN_USERNAME, "password": "päss w0rd&<>\"'"}
        )
        assert right.status_code == 303


# ------------------------------------------------------------------------ CSRF


async def test_mutations_require_csrf_token(admin, db):
    url = "/admin/targets/1"
    for response in [
        await admin.post("/admin/targets", data=TARGET, headers=HTMX),
        await admin.put(url, data=TARGET, headers=HTMX),
        await admin.delete(url, headers=HTMX),
        await delete_target(admin, 1, token="palsu"),
    ]:
        assert response.status_code == 403
    assert await all_targets(db) == []

    response = await admin.delete(url, headers={**HTMX, "X-CSRF-Token": "palsu"})
    assert response.status_code == 403


async def test_token_in_query_string_is_never_accepted(admin, db):
    """Token di URL akan tercatat di log akses dan riwayat browser: selalu ditolak."""
    await add_target(admin, name="API Utama")
    token = await get_csrf(admin)
    response = await admin.delete(f"/admin/targets/1?csrf_token={token}", headers=HTMX)
    assert response.status_code == 403
    assert await all_targets(db)  # target tidak terhapus


async def test_admin_panel_sends_csrf_token_as_header(admin):
    """htmx mengirim request DELETE dengan parameter di URL, bukan body. Token CSRF karena
    itu harus lewat header: input tersembunyi di form akan membuat token ikut ke URL."""
    await add_target(admin, name="API Utama")
    html = (await admin.get("/admin/targets")).text
    assert re.search(r"""hx-headers='\{"X-CSRF-Token": "[A-Za-z0-9_-]{32,}"\}'""", html)
    assert 'hx-delete="/admin/targets/1"' in html  # formulir hapus ikut dirender
    panel_body = html[html.index('id="panel"') :].split(">", 1)[1]
    assert 'name="csrf_token"' not in panel_body


async def test_logout_requires_csrf(admin):
    response = await admin.post("/logout", data={"csrf_token": "palsu"})
    assert response.status_code == 403
    assert (await admin.get("/admin/targets")).status_code == 200


# -------------------------------------------------------------- tambah target


async def test_create_target(admin, db):
    response = await add_target(admin, name="API Utama")
    assert response.status_code == 200
    assert 'Target "API Utama" ditambahkan.' in plain(response.text)

    [target] = await all_targets(db)
    assert target.name == "API Utama"
    assert target.url == TARGET["url"]
    assert (target.interval_seconds, target.timeout_seconds, target.expected_status) == (
        60,
        10,
        200,
    )
    assert target.is_active is True
    assert target.created_at.tzinfo is not None


async def test_create_inactive_target(admin, db):
    response = await add_target(admin, is_active="")
    assert response.status_code == 200
    [target] = await all_targets(db)
    assert target.is_active is False


async def test_form_is_reset_after_create(admin):
    response = await add_target(admin, name="API Utama")
    # Respons berisi panel baru: formulir kosong dan target di daftar.
    assert 'value="API Utama"' not in response.text
    assert 'hx-post="/admin/targets"' in response.text
    assert "/admin/targets/1/edit" in response.text


async def test_failed_validation_keeps_submitted_values(admin, db):
    response = await add_target(admin, name="API Utama", interval_seconds="10")
    assert response.status_code == 422
    assert 'value="API Utama"' in response.text
    assert "Interval minimal 30 detik" in response.text
    assert 'id="e-interval_seconds"' in response.text
    assert 'aria-invalid="true"' in response.text
    assert await all_targets(db) == []


async def test_create_rejects_duplicate_name_ignoring_case(admin):
    await add_target(admin, name="API Utama")
    response = await add_target(admin, name="api utama")
    assert response.status_code == 422
    assert "Nama sudah dipakai target lain." in response.text


async def test_create_rejects_private_address_when_disabled(app_factory, db):
    async with app_factory(make_settings(allow_private_networks=False)) as client:
        await login(client)
        response = await add_target(client, url="http://localhost:8080/")
    assert response.status_code == 422
    assert "ALLOW_PRIVATE_NETWORKS" in response.text
    assert await all_targets(db) == []


async def test_number_of_targets_is_limited(app_factory):
    async with app_factory(make_settings(max_targets=1)) as client:
        await login(client)
        assert (await add_target(client, name="Satu")).status_code == 200
        response = await add_target(client, name="Dua")
    assert response.status_code == 422
    assert "mencapai batas (1)" in response.text


async def test_admin_page_shows_address_policy(app_factory):
    async with app_factory(make_settings(allow_private_networks=False)) as client:
        await login(client)
        html = (await client.get("/admin/targets")).text
    assert "ditolak oleh konfigurasi" in " ".join(html.split())


# -------------------------------------------------------------- ubah target


async def test_update_target(admin, db):
    await add_target(admin, name="API Utama")
    response = await admin.put(
        "/admin/targets/1",
        data={
            "name": "API Utama v2",
            "url": "http://127.0.0.1:9/v2",
            "interval_seconds": "120",
            "timeout_seconds": "20",
            "expected_status": "204",
        },
        headers=await htmx_headers(admin),
    )
    assert response.status_code == 200
    assert 'Target "API Utama v2" diperbarui.' in plain(response.text)
    target = await target_by_id(db, 1)
    assert (target.name, target.url, target.interval_seconds, target.timeout_seconds) == (
        "API Utama v2",
        "http://127.0.0.1:9/v2",
        120,
        20,
    )
    assert (target.expected_status, target.is_active) == (204, False)


async def test_update_validates_input(admin, db):
    await add_target(admin, name="API Utama")
    response = await admin.put(
        "/admin/targets/1",
        data={**TARGET, "timeout_seconds": "61"},
        headers=await htmx_headers(admin),
    )
    assert response.status_code == 422
    assert "lebih besar dari interval" in plain(response.text)
    assert (await target_by_id(db, 1)).timeout_seconds == 10


async def test_update_keeps_own_name(admin, db):
    await add_target(admin, name="API Utama")
    response = await admin.put(
        "/admin/targets/1",
        data={**TARGET, "name": "API UTAMA"},
        headers=await htmx_headers(admin),
    )
    assert response.status_code == 200
    assert (await target_by_id(db, 1)).name == "API UTAMA"


async def test_pausing_target_closes_open_incident(admin, db):
    target = await make_target(db, name="API Utama", url="http://127.0.0.1:9/")
    async with db() as session, session.begin():
        session.add(Incident(target_id=target.id, started_at=dt.datetime.now(dt.UTC)))
    response = await admin.put(
        "/admin/targets/1",
        data={**TARGET, "is_active": ""},
        headers=await htmx_headers(admin),
    )
    assert response.status_code == 200
    async with db() as session:
        incident = await session.get(Incident, 1)
    assert incident.resolved_at is not None


async def test_edit_form_is_prefilled(admin, db):
    await add_target(admin, name="API Utama", interval_seconds="300")
    response = await admin.get("/admin/targets/1/edit", headers=HTMX)
    assert response.status_code == 200
    assert 'hx-put="/admin/targets/1"' in response.text
    # Atribut `value` tidak bersebelahan dengan `name` di markup, jadi dicari dengan pola.
    assert re.search(r'name="interval_seconds"[^>]*value="300"', response.text)
    assert 'name="name"\n' in response.text or 'value="API Utama"' in response.text
    assert "Ubah target" in response.text


async def test_new_target_form_resets_edit_mode(admin):
    await add_target(admin, name="API Utama")
    response = await admin.get("/admin/targets/new", headers=HTMX)
    assert response.status_code == 200
    assert 'hx-post="/admin/targets"' in response.text
    assert "Tambah target" in response.text


# ------------------------------------------------------------- hapus target


async def test_delete_target_removes_history(admin, db):
    from sqlalchemy import func

    from app import service
    from app.checker import CheckOutcome

    target = await make_target(db, name="API Utama")
    await service.record_check(db, target, CheckOutcome(False, None, 5, "gagal"))
    response = await delete_target(admin, 1)
    assert response.status_code == 200
    assert 'Target "API Utama" dihapus.' in plain(response.text)
    async with db() as session:
        targets = await session.scalar(select(func.count()).select_from(Target))
        results = await session.scalar(select(func.count()).select_from(CheckResult))
        incidents = await session.scalar(select(func.count()).select_from(Incident))
    assert (targets, results, incidents) == (0, 0, 0)


# ------------------------------------------------------- target tidak ditemukan


async def test_missing_target_is_404(admin):
    token = await get_csrf(admin)
    responses = [
        await admin.get("/admin/targets/999/edit", headers=HTMX),
        await admin.put("/admin/targets/999", data=TARGET, headers={**HTMX, "X-CSRF-Token": token}),
        await delete_target(admin, 999, token=token),
    ]
    assert [response.status_code for response in responses] == [404, 404, 404]
    assert "Target tidak ditemukan" in responses[0].text


# ------------------------------------------------------------------ validasi


async def test_validation_messages(admin):
    cases = [
        ({"name": ""}, "Nama wajib diisi."),
        ({"name": "x" * 101}, "maksimal 100 karakter"),
        ({"url": ""}, "URL wajib diisi."),
        ({"url": "ftp://contoh.id"}, "diawali http://"),
        ({"url": "http://user:pass@contoh.id/"}, "username/password"),
        ({"interval_seconds": "abc"}, "angka bulat"),
        ({"interval_seconds": "29"}, "Interval minimal 30 detik"),
        ({"timeout_seconds": "0"}, "Timeout minimal 1 detik"),
        ({"timeout_seconds": "61"}, "lebih besar dari interval"),
        ({"expected_status": "42"}, "antara 100 dan 599"),
        ({"expected_status": ""}, "Wajib diisi"),
    ]
    for changes, message in cases:
        response = await add_target(admin, **changes)
        assert response.status_code == 422, changes
        assert message in plain(response.text), (changes, message)
