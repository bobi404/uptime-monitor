"""Definisi metrics Prometheus.

Dua kelompok metrics:

- `http_*`: trafik ke aplikasi sendiri. Diupdate langsung di memori oleh middleware
  karena permintaan memang ditangani proses ini.
- `monitor_*`: hasil pengecekan target. Dikerjakan proses worker yang terpisah, jadi
  tidak bisa memakai penghitung di memori. Nilainya dibaca dari database setiap kali
  `/metrics` diambil (lihat `MonitorCollector` dan `app/service.py`).
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field

from prometheus_client import (
    CONTENT_TYPE_PLAIN_0_0_4,
    GC_COLLECTOR,
    PLATFORM_COLLECTOR,
    PROCESS_COLLECTOR,
    CollectorRegistry,
    Counter,
    Histogram,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.metrics_core import (
    CounterMetricFamily,
    GaugeMetricFamily,
    HistogramMetricFamily,
)

# Batas bucket (detik) untuk waktu respons target. Bucket terakhir (+Inf) ditambahkan
# saat metrics ditulis.
DURATION_BUCKETS = (0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
# Batas bucket (detik) untuk latensi aplikasi sendiri (jauh lebih cepat).
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5)


class HttpMetrics:
    """Metrics trafik aplikasi sendiri, diupdate oleh `HttpMetricsMiddleware`."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self.requests = Counter(
            "http_requests_total",
            "Jumlah request HTTP yang diterima aplikasi.",
            ["method", "path", "status"],
            registry=registry,
        )
        self.request_duration = Histogram(
            "http_request_duration_seconds",
            "Durasi penanganan request aplikasi.",
            ["path"],
            buckets=HTTP_DURATION_BUCKETS,
            registry=registry,
        )

    def observe(self, method: str, path: str, status: int, duration: float) -> None:
        self.requests.labels(method, path, str(status)).inc()
        self.request_duration.labels(path).observe(duration)


@dataclass(slots=True)
class MonitorTarget:
    """Nilai metrics satu target, dibaca dari database."""

    name: str
    # None berarti target belum pernah dicek.
    is_up: bool | None
    up_count: int = 0
    down_count: int = 0
    duration_count: int = 0
    duration_sum_seconds: float = 0.0
    duration_buckets: list[int] = field(default_factory=list)


@dataclass(slots=True)
class MonitorSnapshot:
    targets: list[MonitorTarget] = field(default_factory=list)
    # Detik Unix hasil cek terakhir dari target mana pun (None bila belum ada).
    # Tanpa ini, Prometheus tidak bisa membedakan "target UP" dari "worker mati",
    # karena gauge dari database tidak pernah menjadi stale selama worker tidak
    # menghasilkan nilai baru.
    last_check_timestamp: float | None = None


class MonitorCollector:
    """Menuliskan snapshot metrics monitor_* (dari database) dalam format Prometheus."""

    def __init__(self) -> None:
        self.snapshot = MonitorSnapshot()

    def collect(self) -> Iterator[GaugeMetricFamily | CounterMetricFamily | HistogramMetricFamily]:
        up = GaugeMetricFamily("monitor_target_up", "1 jika UP, 0 jika DOWN.", labels=["target"])
        total = CounterMetricFamily(
            "monitor_check_total", "Jumlah pengecekan per hasil.", labels=["target", "result"]
        )
        duration = HistogramMetricFamily(
            "monitor_check_duration_seconds",
            "Waktu respons target.",
            labels=["target"],
        )

        for target in self.snapshot.targets:
            if target.is_up is not None:
                up.add_metric([target.name], float(target.is_up))
            total.add_metric([target.name, "up"], float(target.up_count))
            total.add_metric([target.name, "down"], float(target.down_count))
            if target.duration_count:
                # Bucket harus kumulatif dan yang terakhir (+Inf) sama dengan jumlah pengamatan.
                buckets = [
                    (str(le), count)
                    for le, count in zip(DURATION_BUCKETS, target.duration_buckets, strict=True)
                ]
                buckets.append(("+Inf", float(target.duration_count)))
                duration.add_metric([target.name], buckets, target.duration_sum_seconds)

        yield up
        yield total
        yield duration

        heartbeat = GaugeMetricFamily(
            "monitor_last_check_timestamp_seconds",
            "Detik Unix hasil cek terakhir; memberi tahu bila worker berhenti.",
        )
        if self.snapshot.last_check_timestamp is not None:
            heartbeat.add_metric([], self.snapshot.last_check_timestamp)
        yield heartbeat


def create_registry() -> tuple[CollectorRegistry, HttpMetrics, MonitorCollector]:
    """Registry baru per aplikasi, ditambah metrics bawaan proses Python (CPU, memori)."""
    # Siri `*_created` hanya berguna di OpenMetrics; format teks tidak membutuhkannya.
    disable_created_metrics()
    registry = CollectorRegistry()
    for collector in (PROCESS_COLLECTOR, PLATFORM_COLLECTOR, GC_COLLECTOR):
        registry.register(collector)
    http_metrics = HttpMetrics(registry)
    monitor_collector = MonitorCollector()
    registry.register(monitor_collector)
    return registry, http_metrics, monitor_collector


def render_metrics(registry: CollectorRegistry) -> bytes:
    """Tulis metrics dalam format teks Prometheus.

    `generate_latest` hanya bisa dipanggil dari kode sinkron, jadi snapshot monitor_*
    sudah diisi dari database sebelum fungsi ini dipanggil.
    """
    return generate_latest(registry)


__all__ = [
    "CONTENT_TYPE_PLAIN_0_0_4",
    "DURATION_BUCKETS",
    "HTTP_DURATION_BUCKETS",
    "HttpMetrics",
    "MonitorCollector",
    "MonitorSnapshot",
    "MonitorTarget",
    "create_registry",
    "render_metrics",
]
