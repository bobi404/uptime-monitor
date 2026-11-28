"""FastAPI app: halaman status publik, admin, health, dan metrics.

Jalankan dengan: uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp

from app import service
from app.badge import render_badge
from app.checker import BlockedAddress, assert_url_allowed
from app.config import Settings, get_settings
from app.db import create_engine, create_session_factory
from app.formatting import format_ago, format_datetime, format_duration
from app.forms import DEFAULTS, TargetValues, parse_target_form, target_to_form
from app.logging_setup import setup_logging
from app.metrics import CONTENT_TYPE_PLAIN_0_0_4, create_registry, render_metrics
from app.middleware import HttpMetricsMiddleware, SecurityHeadersMiddleware
from app.models import MIN_INTERVAL_SECONDS, CheckResult, Incident, Target
from app.security import (
    CSRFRejected,
    LoginRequired,
    LoginThrottle,
    client_ip,
    csrf_token,
    is_authenticated,
    require_admin,
    require_csrf,
    start_session,
    verify_credentials,
)

logger = logging.getLogger("app.web")

STATIC_DIR = Path(__file__).parent / "static"
TEMPLATE_DIR = Path(__file__).parent / "templates"

# Batas waktu /health menunggu jawaban database.
HEALTH_TIMEOUT_SECONDS = 3.0
# Seberapa sering halaman status dimuat ulang lewat HTMX (detik).
STATUS_REFRESH_SECONDS = 30
# Ukuran gambar grafik (koordinat SVG); lebar layar mengikuti kontainer.


@dataclass(slots=True)
class StatusRow:
    """Satu baris di halaman status."""

    target: Target
    last: CheckResult | None
    # (jumlah cek, jumlah up) dalam 24 jam terakhir; None bila belum ada data.
    window: tuple[int, int] | None

    @property
    def uptime_percent(self) -> float | None:
        if not self.window or not self.window[0]:
            return None
        return 100.0 * self.window[1] / self.window[0]

    @property
    def is_stale(self) -> bool:
        """Hasil cek terakhir sudah lewat dari jadwalnya: worker mungkin tidak berjalan."""
        if self.last is None:
            return False
        limit = timedelta(seconds=3 * self.target.interval_seconds + self.target.timeout_seconds)
        return datetime.now(UTC) - self.last.checked_at > limit


@dataclass(slots=True)
class Summary:
    """Angka ringkasan di atas daftar status."""

    up: int
    down: int
    # Belum pernah dicek, atau hasil terakhirnya sudah kedaluwarsa.
    pending: int
    avg_uptime: float | None


def summarize(rows: list[StatusRow]) -> Summary:
    fresh = [row for row in rows if row.last is not None and not row.is_stale]
    up = sum(1 for row in fresh if row.last.is_up)
    percents = [row.uptime_percent for row in rows if row.uptime_percent is not None]
    return Summary(
        up=up,
        down=len(fresh) - up,
        pending=len(rows) - len(fresh),
        avg_uptime=sum(percents) / len(percents) if percents else None,
    )


@dataclass(slots=True)
class ChartSlot:
    """Satu batang grafik: 10 menit. `bucket` None berarti belum ada data."""

    start: datetime
    bucket: service.HistoryBucket | None
    # Teks tooltip (dibaca app.js lewat data-tip).
    tip: str = ""


@dataclass(slots=True)
class IncidentRow:
    incident: Incident
    target_name: str
    now: datetime

    @property
    def duration(self) -> timedelta:
        end = self.incident.resolved_at if self.incident.resolved_at is not None else self.now
        return end - self.incident.started_at


def nice_ceiling(value: float) -> float:
    """Bulatkan ke atas ke angka bulat (1, 2, 2.5, 5 × 10^n) untuk sumbu grafik."""
    if value <= 100:
        return 100.0
    magnitude = 10 ** math.floor(math.log10(value))
    for multiple in (1, 2, 2.5, 5, 10):
        if value <= multiple * magnitude:
            return multiple * magnitude
    return 10 * magnitude


def slot_tip(bucket: service.HistoryBucket) -> str:
    """Teks tooltip satu batang grafik."""
    end = bucket.start + service.HISTORY_BUCKET
    head = f"{format_datetime(bucket.start)} – {end:%H:%M} UTC · "
    result = f"UP ({bucket.up}/{bucket.total} cek berhasil)"
    if bucket.is_down:
        result = f"DOWN ({bucket.up}/{bucket.total} cek berhasil)"
    if bucket.avg_ms is None or bucket.max_ms is None:
        return head + result + " · tidak ada respons"
    return head + result + f" · rata-rata {bucket.avg_ms:.0f} ms · maks {bucket.max_ms} ms"


def chart_slots(history: list[service.HistoryBucket]) -> list[ChartSlot]:
    """Lengkapi riwayat 24 jam dengan slot kosong, dari yang terlama ke terbaru."""
    step = service.HISTORY_BUCKET
    newest = service.bucket_start(datetime.now(UTC), step)
    first = newest - (service.CHART_SLOTS - 1) * step
    by_start = {bucket.start: bucket for bucket in history}
    slots = []
    for index in range(service.CHART_SLOTS):
        start = first + index * step
        bucket = by_start.get(start)
        slots.append(ChartSlot(start=start, bucket=bucket, tip=slot_tip(bucket) if bucket else ""))
    return slots


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def render(
    request: Request,
    name: str,
    context: dict[str, object] | None = None,
    status_code: int = 200,
    headers: dict[str, str] | None = None,
):
    templates: Jinja2Templates = request.app.state.templates
    settings: Settings = request.app.state.settings
    base = {
        "site_name": settings.site_name,
        "is_admin": is_authenticated(request),
        "csrf_token": csrf_token(request),
        "allow_private": settings.allow_private_networks,
        "max_targets": settings.max_targets,
        "min_interval": MIN_INTERVAL_SECONDS,
    }
    return templates.TemplateResponse(
        request, name, {**base, **(context or {})}, status_code=status_code, headers=headers
    )


def error_page(
    request: Request, status: int, title: str, message: str, headers: dict[str, str] | None = None
):
    return render(
        request,
        "error.html",
        {"status": status, "title": title, "message": message},
        status_code=status,
        headers=headers,
    )


async def status_rows(session: AsyncSession) -> list[StatusRow]:
    targets = await service.active_targets(session)
    target_ids = [target.id for target in targets]
    latest = await service.latest_results(session, target_ids)
    totals = await service.uptime_totals(session, target_ids)
    return [StatusRow(target, latest.get(target.id), totals.get(target.id)) for target in targets]


async def incident_rows(session: AsyncSession) -> list[IncidentRow]:
    now = datetime.now(UTC)
    return [
        IncidentRow(incident, name, now)
        for incident, name in await service.recent_incidents(session)
    ]


async def panel_context(
    session: AsyncSession,
    *,
    notice: str | None = None,
    editing: Target | None = None,
    values: dict[str, str] | None = None,
    errors: dict[str, str] | None = None,
) -> dict[str, object]:
    """Data untuk panel admin: formulir dan daftar semua target (aktif maupun dijeda)."""
    targets = (
        (await session.execute(select(Target).order_by(func.lower(Target.name), Target.id)))
        .scalars()
        .all()
    )
    latest = await service.latest_results(session, [target.id for target in targets])
    return {
        "rows": [StatusRow(target, latest.get(target.id), None) for target in targets],
        "notice": notice,
        "editing": editing,
        "values": values if values is not None else DEFAULTS,
        "errors": errors or {},
    }


async def validate_with_database(
    session: AsyncSession, settings: Settings, values: TargetValues, *, exclude_id: int | None
) -> dict[str, str]:
    """Pemeriksaan yang butuh database atau jaringan: nama unik, batas jumlah target, alamat URL."""
    errors: dict[str, str] = {}

    duplicate = (
        select(func.count())
        .select_from(Target)
        .where(func.lower(Target.name) == values.name.lower())
    )
    if exclude_id is not None:
        duplicate = duplicate.where(Target.id != exclude_id)
    if await session.scalar(duplicate):
        errors["name"] = "Nama sudah dipakai target lain."

    if exclude_id is None:
        total = await session.scalar(select(func.count()).select_from(Target))
        if total is not None and total >= settings.max_targets:
            errors["_form"] = (
                f"Jumlah target sudah mencapai batas ({settings.max_targets}). "
                "Hapus target lain dahulu, atau naikkan MAX_TARGETS."
            )

    try:
        await assert_url_allowed(values.url, allow_private=settings.allow_private_networks)
    except BlockedAddress as exc:
        errors["url"] = (
            f"Ditolak: {exc}. "
            "Set ALLOW_PRIVATE_NETWORKS=true bila memang ingin memantau host internal."
        )
    return errors


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.session_factory() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
AdminAndCsrf = (Depends(require_admin), Depends(require_csrf))


def create_app(settings: Settings | None = None) -> ASGIApp:
    """Buat aplikasi. `settings` bisa diberikan langsung (untuk test); jika tidak,
    dibaca dari environment variable."""
    settings = settings if settings is not None else get_settings()
    setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logger.info("Aplikasi dimulai", extra={"database": settings.database_url_masked})
        try:
            yield
        finally:
            await app.state.engine.dispose()

    app = FastAPI(
        title=settings.site_name,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        # Telemetri bawaan FastAPI tidak dipakai; dimatikan supaya nilai input form
        # (misalnya password saat validasi gagal) tidak pernah ditangkap pihak lain.
        telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False},
    )

    registry, http_metrics, monitor_collector = create_registry()
    engine = create_engine(settings.database_url.get_secret_value(), pool_size=5, max_overflow=5)
    templates = Jinja2Templates(directory=TEMPLATE_DIR)
    templates.env.filters.update(duration=format_duration, ago=format_ago, dt=format_datetime)
    templates.env.globals["now"] = lambda: datetime.now(UTC)
    templates.env.filters["clock"] = lambda value: f"{value.astimezone(UTC):%H:%M}"

    app.state.settings = settings
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.registry = registry
    app.state.http_metrics = http_metrics
    app.state.monitor_collector = monitor_collector
    app.state.login_throttle = LoginThrottle()
    app.state.templates = templates

    app.add_middleware(HttpMetricsMiddleware, metrics=http_metrics)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key.get_secret_value(),
        session_cookie="uptime_session",
        max_age=settings.session_ttl_hours * 3600,
        https_only=settings.session_cookie_secure,
        same_site="lax",
    )
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    # ------------------------------------------------------------------ publik

    @app.get("/", response_class=HTMLResponse)
    async def status_page(request: Request, session: SessionDep):
        rows = await status_rows(session)
        return render(
            request,
            "index.html",
            {
                "rows": rows,
                "summary": summarize(rows),
                "incidents": await incident_rows(session),
                "refresh_seconds": STATUS_REFRESH_SECONDS,
            },
        )

    @app.get("/partials/status", response_class=HTMLResponse)
    async def status_fragment(request: Request, session: SessionDep):
        """Bagian halaman status yang dimuat ulang HTMX secara berkala."""
        rows = await status_rows(session)
        return render(
            request,
            "_status.html",
            {"rows": rows, "summary": summarize(rows), "refresh_seconds": STATUS_REFRESH_SECONDS},
        )

    @app.get("/targets/{target_id}", response_class=HTMLResponse)
    async def target_detail(request: Request, session: SessionDep, target_id: int):
        # Target yang dijeda tidak ditampilkan ke publik.
        target = await session.get(Target, target_id)
        if target is None or not target.is_active:
            raise HTTPException(404, "Target tidak ditemukan.")

        latest = await service.latest_results(session, [target.id])
        totals = await service.uptime_totals(session, [target.id])
        history = await service.response_history(session, target.id)
        # Sumbu vertikal: angka bulat di atas rata-rata tertinggi.
        scale_max = nice_ceiling(max((bucket.avg_ms or 0 for bucket in history), default=0.0))
        return render(
            request,
            "detail.html",
            {
                "row": StatusRow(target, latest.get(target.id), totals.get(target.id)),
                "slots": chart_slots(history),
                "scale_max": scale_max,
                "incidents": [
                    IncidentRow(incident, target.name, datetime.now(UTC))
                    for incident, _ in await service.recent_incidents(
                        session, target_id=target.id, limit=10
                    )
                ],
                "checks": await service.recent_checks(session, target.id),
            },
        )

    @app.get("/targets/{target_id}/badge.svg")
    async def target_badge(session: SessionDep, target_id: int) -> Response:
        """Badge SVG sederhana untuk ditempel di README."""
        target = await session.get(Target, target_id)
        if target is None or not target.is_active:
            raise HTTPException(404, "Target tidak ditemukan.")
        latest = await service.latest_results(session, [target.id])
        totals = await service.uptime_totals(session, [target.id])
        row = StatusRow(target, latest.get(target.id), totals.get(target.id))
        if row.last is None or row.is_stale:
            state = "unknown"
        else:
            state = "up" if row.last.is_up else "down"
        uptime = f"{row.uptime_percent:.2f}%" if row.uptime_percent is not None else "-"
        return Response(render_badge(target.name, state, uptime), media_type="image/svg+xml")

    # ------------------------------------------------------- health & metrics

    @app.get("/health")
    async def health(request: Request) -> JSONResponse:
        try:
            async with asyncio.timeout(HEALTH_TIMEOUT_SECONDS):
                async with request.app.state.engine.connect() as connection:
                    await connection.execute(text("SELECT 1"))
        except Exception as exc:
            # Satu baris tanpa traceback: /health bisa dipanggil setiap beberapa detik
            # selama database mati.
            logger.warning(
                "Health check: database tidak sehat",
                extra={"error": f"{type(exc).__name__}: {exc}"[:200]},
            )
            return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/metrics")
    async def metrics(request: Request, session: SessionDep) -> Response:
        # Snapshot dibaca dari database, lalu langsung ditulis: tidak ada await di
        # antaranya, jadi nilai yang ditulis selalu hasil baca ini.
        app.state.monitor_collector.snapshot = await service.monitor_snapshot(session)
        # Format teks 0.0.4: terbaca semua versi Prometheus dan scraper lain.
        # Format teks 0.0.4: terbaca oleh semua versi Prometheus dan scraper lain.
        return Response(render_metrics(app.state.registry), media_type=CONTENT_TYPE_PLAIN_0_0_4)

    # ------------------------------------------------------------------- login

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request):
        if is_authenticated(request):
            return RedirectResponse("/admin/targets", status_code=303)
        return render(request, "login.html", {"error": None})

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(request: Request):
        form = await request.form()
        username = str(form.get("username") or "")
        password = str(form.get("password") or "")
        address = client_ip(request)
        throttle: LoginThrottle = request.app.state.login_throttle

        retry_after = throttle.retry_after(address)
        if retry_after == 0 and verify_credentials(settings, username, password):
            throttle.reset(address)
            start_session(request, settings)
            logger.info("Admin login berhasil", extra={"client": address})
            return RedirectResponse("/admin/targets", status_code=303)

        if retry_after == 0:
            # Password dan nama user yang dicoba tidak dicatat. Blokir baru berlaku
            # untuk percobaan berikutnya, jadi percobaan yang gagal tetap dijawab 401.
            logger.warning("Login gagal", extra={"client": address})
            throttle.record_failure(address)
            return render(
                request, "login.html", {"error": "Username atau password salah."}, status_code=401
            )

        if retry_after:
            message = f"Terlalu banyak percobaan yang gagal. Coba lagi dalam {retry_after} detik."
            return render(
                request,
                "login.html",
                {"error": message},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        return render(
            request, "login.html", {"error": "Username atau password salah."}, status_code=401
        )

    @app.post("/logout", dependencies=[Depends(require_csrf)])
    async def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------------- admin

    async def render_panel(
        request: Request, session: AsyncSession, *, status_code: int = 200, **options: object
    ) -> HTMLResponse:
        """Bagian halaman admin yang dikembalikan ke HTMX setelah setiap aksi."""
        context = await panel_context(session, **options)
        return render(request, "admin/_panel.html", context, status_code=status_code)

    @app.get("/admin/targets", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
    async def admin_targets(request: Request, session: SessionDep):
        return render(request, "admin/targets.html", await panel_context(session))

    @app.get(
        "/admin/targets/new", response_class=HTMLResponse, dependencies=[Depends(require_admin)]
    )
    async def new_target_form(request: Request, session: SessionDep):
        """Formulir kosong (dipakai HTMX saat tombol Batal ditekan)."""
        return await render_panel(request, session)

    @app.get(
        "/admin/targets/{target_id}/edit",
        response_class=HTMLResponse,
        dependencies=[Depends(require_admin)],
    )
    async def edit_target_form(request: Request, session: SessionDep, target_id: int):
        target = await session.get(Target, target_id)
        if target is None:
            raise HTTPException(404, "Target tidak ditemukan.")
        return await render_panel(request, session, editing=target, values=target_to_form(target))

    async def save_target(
        request: Request, session: AsyncSession, target_id: int | None
    ) -> HTMLResponse:
        """Validasi dan simpan target (dipakai untuk tambah dan ubah)."""
        target = None
        if target_id is not None:
            target = await session.get(Target, target_id)
            if target is None:
                raise HTTPException(404, "Target tidak ditemukan.")

        values = dict(await request.form())
        parsed, errors = parse_target_form(values)
        if parsed is not None:
            errors = await validate_with_database(session, settings, parsed, exclude_id=target_id)
        if parsed is None or errors:
            return await render_panel(
                request,
                session,
                status_code=422,
                editing=target,
                values=values,
                errors=errors,
            )

        if target is None:
            target = Target(**asdict(parsed))
            session.add(target)
            notice = f'Target "{parsed.name}" ditambahkan.'
        else:
            was_active = target.is_active
            for field, value in asdict(parsed).items():
                setattr(target, field, value)
            if was_active and not target.is_active:
                # Target dijeda: insiden yang masih terbuka ditutup.
                await service.close_open_incident(session, target.id)
            notice = f'Target "{parsed.name}" diperbarui.'
        await session.commit()
        logger.info(
            "Target disimpan",
            extra={"target": parsed.name, "id": target.id, "is_new": target_id is None},
        )
        return await render_panel(request, session, notice=notice)

    @app.post("/admin/targets", response_class=HTMLResponse, dependencies=AdminAndCsrf)
    async def create_target(request: Request, session: SessionDep):
        return await save_target(request, session, None)

    @app.put("/admin/targets/{target_id}", response_class=HTMLResponse, dependencies=AdminAndCsrf)
    async def update_target(request: Request, session: SessionDep, target_id: int):
        return await save_target(request, session, target_id)

    @app.delete(
        "/admin/targets/{target_id}", response_class=HTMLResponse, dependencies=AdminAndCsrf
    )
    async def delete_target(request: Request, session: SessionDep, target_id: int):
        target = await session.get(Target, target_id)
        if target is None:
            raise HTTPException(404, "Target tidak ditemukan.")
        name = target.name
        await session.delete(target)
        await session.commit()
        logger.info("Target dihapus", extra={"target": name, "id": target_id})
        return await render_panel(request, session, notice=f'Target "{name}" dihapus.')

    # ------------------------------------------------------------------ error

    @app.exception_handler(LoginRequired)
    async def login_required(request: Request, exc: LoginRequired):
        if is_htmx(request):
            # HTMX mengikuti header ini dengan redirect di sisi browser.
            return Response(status_code=401, headers={"HX-Redirect": "/login"})
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(CSRFRejected)
    async def csrf_rejected(request: Request, exc: CSRFRejected):
        return error_page(
            request,
            403,
            "Permintaan ditolak",
            "Token keamanan tidak berlaku. Muat ulang halaman lalu coba lagi.",
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # Satu-satunya input di path adalah ID target: yang tidak valid berarti tidak ada.
        return error_page(request, 404, "Halaman tidak ditemukan", "Alamat yang diminta tidak ada.")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        titles = {404: "Halaman tidak ditemukan", 405: "Metode tidak diizinkan"}
        message = exc.detail if isinstance(exc.detail, str) else "Permintaan tidak bisa diproses."
        return error_page(
            request,
            exc.status_code,
            titles.get(exc.status_code, "Permintaan gagal"),
            message,
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        # Detail kesalahan dicatat oleh server (uvicorn), tidak ditampilkan ke pengunjung.
        return error_page(
            request,
            500,
            "Terjadi kesalahan",
            "Aplikasi tidak bisa memproses permintaan ini. Coba beberapa saat lagi.",
        )

    # Header keamanan dipasang paling luar supaya berlaku juga untuk respons error 500.
    return SecurityHeadersMiddleware(app)
