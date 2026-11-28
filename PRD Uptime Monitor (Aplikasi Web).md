# PRD: Uptime Monitor (Aplikasi Web)

Versi 0.2, 27 November 2026. Dokumen ini hanya mencakup aplikasinya. Dockerfile, Docker Compose, CI/CD, dan deployment dikerjakan sendiri di luar PRD ini.

## 1. Ringkasan

**Uptime Monitor** adalah website sederhana untuk memantau apakah website/API tertentu sedang hidup atau mati. Pengguna menambahkan URL yang mau dipantau, sistem mengecek URL itu secara berkala, menyimpan hasilnya, dan menampilkannya di halaman status publik. Aplikasi juga mengekspos metrics dalam format Prometheus.

PRD ini hanya membahas aplikasi web-nya. Containerization, pipeline CI/CD, deployment, dan stack monitoring (Prometheus, Grafana) dikerjakan terpisah dan tidak diatur di sini. Aplikasi hanya perlu siap dijalankan di container: konfigurasi lewat environment variable, log ke stdout, serta endpoint `/health` dan `/metrics`.

## 2. Tujuan

### Tujuan produk

- Bisa menambahkan, mengubah, dan menghapus target yang dipantau.
- Mengecek target secara otomatis dengan interval yang bisa diatur.
- Menampilkan status terkini dan riwayat singkat di halaman publik.
- Mengirim notifikasi saat target mati dan saat pulih.

### Tujuan teknis

- Membangun aplikasi web dengan backend, database, dan proses worker yang terpisah.
- Semua konfigurasi dibaca dari environment variable, dan log ditulis ke stdout.
- Menyediakan endpoint `/health` dan `/metrics` yang siap dipakai Prometheus.
- Menulis test otomatis yang bisa dijalankan dengan satu perintah.

## 3. Asumsi

- Pengguna utama adalah satu orang (kamu sendiri) sebagai admin. Tidak ada registrasi publik.
- Jumlah target kecil, maksimal sekitar 20.
- Bahasa backend: Python (sudah diputuskan).
- Aplikasi nantinya dijalankan di container oleh kamu sendiri, jadi harus bisa dikonfigurasi sepenuhnya lewat environment variable.
- HTTPS dan reverse proxy bukan urusan aplikasi; itu ditangani di sisi infrastruktur.

## 4. Ruang lingkup

### Termasuk (in scope)

- Halaman status publik (read-only).
- Halaman admin sederhana dengan login.
- Worker pengecek berkala.
- Notifikasi saat target mati dan pulih (Telegram atau Discord).
- Endpoint `/health` dan `/metrics`.
- Test otomatis dan README cara menjalankan aplikasi secara lokal.

### Tidak termasuk (out of scope)

- Dockerfile, Docker Compose, pipeline CI/CD, dan deployment.
- Prometheus, Grafana, Alertmanager, dan exporter (hanya endpoint `/metrics` di aplikasi yang termasuk).
- Multi-user, registrasi publik, dan pengecekan dari banyak region.
- Pembayaran, paket langganan, dan mobile app.

## 5. Fitur dan user story

### P0: Wajib untuk MVP

| ID | User story | Kriteria selesai |
| --- | --- | --- |
| F1 | Sebagai admin, saya bisa login agar hanya saya yang mengelola target. | Login dengan username/password dari environment variable, sesi berakhir saat logout. |
| F2 | Sebagai admin, saya bisa menambah, mengubah, dan menghapus target (nama, URL, interval, timeout, status code yang diharapkan). | CRUD berfungsi dan divalidasi (URL valid, interval minimal 30 detik). |
| F3 | Sebagai sistem, saya mengecek target secara berkala. | Worker mengirim request HTTP sesuai interval dan mencatat up/down, status code, serta waktu respons. |
| F4 | Sebagai pengunjung, saya melihat status semua target di halaman publik. | Halaman menampilkan status terkini (UP/DOWN), waktu respons terakhir, dan persentase uptime 24 jam. |
| F5 | Sebagai operator, saya bisa mengecek kesehatan aplikasi. | `GET /health` mengembalikan 200 bila app dan database sehat. |
| F6 | Sebagai Prometheus, saya bisa mengambil metrics aplikasi. | `GET /metrics` mengeluarkan metrics dalam format Prometheus. |

### P1: Penting

| ID | User story | Kriteria selesai |
| --- | --- | --- |
| F7 | Sebagai admin, saya mendapat notifikasi saat target mati dan saat pulih. | Worker mengirim pesan ke Telegram atau Discord saat status berubah, satu pesan per perubahan. |
| F8 | Sebagai pengunjung, saya melihat riwayat insiden. | Daftar insiden dengan waktu mulai, waktu selesai, dan durasi. |
| F9 | Sebagai pengunjung, saya melihat grafik waktu respons 24 jam. | Grafik sederhana per target di halaman detail. |

### P2: Tambahan kalau sempat

- Pengecekan TCP port dan SSL certificate expiry.
- Badge status (gambar SVG) yang bisa ditempel di README.
- Pembersihan otomatis data hasil cek yang lebih tua dari 30 hari.

## 6. Kebutuhan non-fungsional

- **Siap di-container-kan:** semua konfigurasi dari environment variable, log ke stdout/stderr, dan berhenti dengan rapi saat menerima SIGTERM.
- **Stateless:** semua state ada di database, sehingga app dan worker bisa dijalankan ulang kapan saja.
- **Ringan:** app, worker, dan database cukup berjalan dengan RAM sekitar 512 MB.
- **Aman dasar:** secret tidak ada di kode, password admin tidak muncul di log, dan input URL divalidasi. Alamat internal (localhost, IP privat) ditolak kecuali diaktifkan lewat konfigurasi.
- **Dapat diamati:** log terstruktur (JSON) dan metrics di `/metrics`.
- **Teruji:** ada test untuk logika pengecekan, API, dan validasi.

## 7. Tech stack

| Lapisan | Pilihan | Alasan |
| --- | --- | --- |
| Backend/API | Python 3.12 + FastAPI | Cepat dipelajari, ada library `prometheus-client` yang matang. |
| Frontend | Jinja2 template + HTMX (server-rendered) | Tidak perlu build frontend terpisah. |
| Worker | Proses Python terpisah (kode sama, entrypoint berbeda) | Pengecekan berkala tidak mengganggu request web. |
| Database | PostgreSQL 16 | Standar industri dan mudah dijalankan di container. |
| ORM dan migrasi | SQLAlchemy + Alembic | Skema database berversi dan bisa diulang. |
| Metrics | prometheus-client | Mengekspos `/metrics`. |
| Testing dan lint | pytest, ruff | Siap dipakai di pipeline nanti. |
| Dependency | pip + `requirements.txt` | Build bisa diulang dengan versi yang terkunci. |

## 8. Arsitektur

```
Pengunjung / Admin ──> App (FastAPI) ──> PostgreSQL
                              ▲
Worker ───────────────────────┘
(cek target ke internet, simpan hasil)

Prometheus (di luar PRD) ──scrape──> App /metrics
```

Catatan desain: **database** menyimpan riwayat cek untuk halaman status, sedangkan **Prometheus** menyimpan metrics untuk dashboard teknis dan alert. Keduanya sengaja dipisah supaya kamu paham fungsi masing-masing.

## 9. Model data

**targets**

- `id`, `name`, `url`, `interval_seconds`, `timeout_seconds`, `expected_status`, `is_active`, `created_at`

**check\_results**

- `id`, `target_id`, `checked_at`, `is_up`, `status_code`, `response_time_ms`, `error_message`

**incidents** (P1)

- `id`, `target_id`, `started_at`, `resolved_at`

## 10. Endpoint

| Method | Path | Akses | Fungsi |
| --- | --- | --- | --- |
| GET | `/` | Publik | Halaman status |
| GET | `/targets/{id}` | Publik | Detail dan riwayat target |
| GET | `/health` | Internal | Cek kesehatan app dan database |
| GET | `/metrics` | Internal (tidak diekspos ke publik) | Metrics Prometheus |
| POST | `/login`, `/logout` | Publik | Autentikasi admin |
| GET/POST/PUT/DELETE | `/admin/targets` | Admin | Kelola target |

## 11. Metrics yang diekspos aplikasi

| Metric | Tipe | Label | Fungsi |
| --- | --- | --- | --- |
| `monitor_target_up` | Gauge | `target` | 1 jika UP, 0 jika DOWN |
| `monitor_check_total` | Counter | `target`, `result` | Jumlah pengecekan sukses/gagal |
| `monitor_check_duration_seconds` | Histogram | `target` | Waktu respons target |
| `http_requests_total` | Counter | `method`, `path`, `status` | Trafik ke aplikasi sendiri |
| `http_request_duration_seconds` | Histogram | `path` | Latensi aplikasi sendiri |

Karena jumlah target kecil, label `target` aman. Jangan memakai nilai yang bervariasi tanpa batas (misalnya user ID) sebagai label.

## 12. Struktur repo

```
uptime-monitor/
├── app/
│   ├── main.py        # FastAPI app dan routes
│   ├── worker.py      # loop pengecekan target
│   ├── models.py      # model data
│   ├── db.py          # koneksi database
│   ├── metrics.py     # definisi metrics Prometheus
│   ├── config.py      # baca environment variable
│   └── templates/     # Jinja2
├── migrations/        # Alembic
├── tests/
├── requirements.txt
├── .env.example
└── README.md
```

## 13. Roadmap pengembangan

| Milestone | Isi | Hasil |
| --- | --- | --- |
| M1 | Skema database, migrasi, CRUD target, login admin | Admin bisa mengelola target |
| M2 | Worker pengecekan dan penyimpanan hasil | Tabel `check_results` terisi otomatis |
| M3 | Halaman status publik dan detail target | Status dan uptime 24 jam tampil |
| M4 | Endpoint `/health` dan `/metrics` | Siap di-scrape Prometheus |
| M5 | Notifikasi Telegram/Discord dan riwayat insiden (P1) | Pesan terkirim saat status berubah |
| M6 | Test, README, dan perapihan | Siap dijalankan di container |

## 14. Kriteria sukses

- Semua fitur P0 berjalan di lokal dengan satu database PostgreSQL.
- Target uji yang dimatikan berubah menjadi DOWN dalam satu interval pengecekan.
- `/metrics` bisa dibaca Prometheus tanpa error dan memuat metrics di bagian 11.
- Seluruh test lolos dengan satu perintah (`pytest`).
- README cukup jelas sehingga aplikasi bisa dijalankan dari nol hanya dengan environment variable dan database kosong.

## 15. Risiko

| Risiko | Dampak | Mitigasi |
| --- | --- | --- |
| Worker tertahan saat banyak target lambat | Pengecekan terlambat | Timeout ketat dan eksekusi paralel dengan batas jumlah. |
| Data `check_results` membengkak | Database lambat dan penuh | Index pada `target_id` dan `checked_at`, pembersihan data lama (P2). |
| URL target dipakai untuk mengakses alamat internal (SSRF) | Kebocoran data internal | Validasi URL dan blokir alamat privat secara default. |
| Label metrics terlalu banyak (high cardinality) | Prometheus boros memori | Label hanya `target`, dengan jumlah terbatas. |
| Scope membengkak | Project tidak selesai | Kerjakan P0 dulu, P1 dan P2 setelah MVP berjalan. |

## 16. Pertanyaan terbuka

- Berapa lama data hasil pengecekan disimpan (misalnya 30 hari)?
- Notifikasi: Telegram atau Discord?
- Apakah halaman admin perlu mendukung lebih dari satu akun nanti?
