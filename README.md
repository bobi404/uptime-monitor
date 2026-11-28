# Uptime Monitor

Website sederhana untuk memantau apakah website/API tertentu sedang hidup atau mati. Tambahkan
URL yang ingin dipantau, worker mengeceknya secara berkala, hasilnya tersimpan di PostgreSQL dan
tampil di [halaman status publik](#menjalankan-dari-nol). Aplikasi juga mengekspos metrics dalam
format Prometheus dan mengirim notifikasi Telegram/Discord saat target mati atau pulih.

Dibangun sesuai [PRD Uptime Monitor](PRD%20Uptime%20Monitor%20(Aplikasi%20Web).md): Python 3.12 +
FastAPI, Jinja2 + HTMX (tanpa build frontend), worker sebagai proses terpisah, PostgreSQL 16,
SQLAlchemy + Alembic, `prometheus-client`, pytest + ruff. Dockerfile, Compose, dan CI/CD sengaja
tidak ada di sini (di luar PRD); aplikasi siap di-container-kan: konfigurasi sepenuhnya lewat
environment variable, log JSON ke stdout, berhenti rapi saat SIGTERM, dan ada `/health` + `/metrics`.

## Fitur

- Login admin (username/password dari environment variable), sesi cookie bertanda tangan.
- CRUD target: nama, URL, interval (≥ 30 detik), timeout, kode status yang diharapkan, aktif/jeda.
- Worker mengecek semua target aktif secara paralel (batas `CHECK_CONCURRENCY`) dengan timeout ketat.
- Halaman status publik (dimuat ulang otomatis tiap 30 detik lewat HTMX, tanpa kedip) + halaman detail per target:
  uptime 24 jam, grafik waktu respons 24 jam (SVG, tanpa JS chart), riwayat insiden dan cek.
- Notifikasi saat target mati dan pulih (Telegram dan/atau Discord), satu pesan per perubahan.
- Endpoint `/health` dan `/metrics` (5 metrics PRD + metrics proses Python).
- Pembersihan otomatis hasil cek lebih tua dari `RETENTION_DAYS` hari.
- Badge SVG per target untuk ditempel di README.

## Arsitektur

```
Pengunjung / Admin ──> App (FastAPI) ──> PostgreSQL
                             ▲                ▲
Worker ──── cek target ──────┘  simpan hasil ──┘
Prometheus (di luar PRD) ──scrape──> App /metrics
```

App dan worker memakai kode yang sama dengan entrypoint berbeda. Semua state ada di database;
keduanya bisa dihentikan/dijalankan ulang kapan saja.

### Keputusan desain yang perlu diketahui

- **Redirect tidak diikuti.** Target dianggap UP bila URL itu sendiri membalas kode status yang
  diharapkan; `302 → halaman login` berarti DOWN (atau isi `expected_status` = 302). Selain lebih
  jujur, ini menutup celah SSRF lewat redirect.
- **Alamat internal ditolak secara bawaan.** Saat disimpan dan setiap kali dicek, nama host
  diselesaikan via DNS; bila salah satu hasilnya bukan alamat publik (localhost, privat,
  link-local, reserved, multicast), cek dibatalkan tanpa mengirim apa pun. Koneksi sengaja
  dialamatkan ke IP hasil validasi sementara Host/SNI tetap nama asli, sehingga DNS tidak bisa
  "berubah pikiran" ke alamat internal di antara validasi dan koneksi (DNS rebinding). Untuk
  memantau host internal, set `ALLOW_PRIVATE_NETWORKS=true`.
- **Metrics `monitor_*` dihitung dari database.** Worker dan app adalah proses terpisah, jadi
  penghitung di memori worker tidak terlihat oleh app. Karena itu penghitung kumulatif disimpan
  di tabel `check_stats` (tidak pernah ikut dibersihkan) dan app membacanya setiap kali
  `/metrics` di-scrape — counter Prometheus tidak pernah turun walau data lama dihapus.
- **Satu worker per database.** Saat mulai, worker mengambil advisory lock PostgreSQL; worker
  kedua keluar dengan kode 1. Dua worker sekaligus berarti cek dan notifikasi ganda.
- **Insiden.** Dibuka saat target tercatat DOWN tanpa ada insiden terbuka, ditutup saat tercatat
  UP atau saat target dijeda. Paling banyak satu insiden terbuka per target (dijamin database).
- **Halaman publik tidak menampilkan URL target** (URL bisa berisi token di query string).
- **CSP ketat tanpa script/style inline** — aset (htmx, CSS, JS kecil) dilayani dari `/static`.

## Menjalankan dari nol

Prasyarat: **Python 3.12** dan **PostgreSQL 16**. Di macOS:
`brew install python@3.12`, dan PostgreSQL paling gampang lewat Docker (perintah di bawah).

1. **Database** (atau pakai PostgreSQL mana pun, sesuaikan `DATABASE_URL`):

   ```bash
   docker run -d --name uptime-monitor-db \
     -e POSTGRES_USER=uptime -e POSTGRES_PASSWORD=uptime -e POSTGRES_DB=uptime \
     -p 5432:5432 -v uptime-monitor-pgdata:/var/lib/postgresql/data \
     postgres:16
   # database terpisah untuk pytest:
   docker exec uptime-monitor-db psql -U uptime -d uptime \
     -c "CREATE DATABASE uptime_test OWNER uptime;"
   ```

2. **Virtualenv dan dependensi** (versi terkunci di `requirements*.txt`):

   ```bash
   python3.12 -m venv .venv
   .venv/bin/pip install -r requirements-dev.txt   # runtime + test + lint
   # untuk image produksi cukup: .venv/bin/pip install -r requirements.txt
   ```

3. **Konfigurasi** — salin contoh lalu isi minimal 4 nilai wajib:

   ```bash
   cp .env.example .env
   .venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"   # untuk SECRET_KEY
   ```

4. **Migrasi skema** (database boleh kosong):

   ```bash
   .venv/bin/alembic upgrade head
   ```

5. **Jalankan app dan worker** (dua terminal; keduanya membaca `.env`):

   ```bash
   .venv/bin/uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
   .venv/bin/python -m app.worker
   ```

6. Buka <http://localhost:8000> → **Masuk** (username/password dari `.env`) → tambah target.
   Worker mengecek target baru dalam satu detik.

Untuk berhenti: `Ctrl+C` di masing-masing terminal (SIGTERM ditangani rapi). Untuk menjalankan
lagi setelah Docker restart: `docker start uptime-monitor-db`.

## Test dan lint

```bash
.venv/bin/pytest            # 170+ test; butuh database uptime_test (langkah 1)
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Membuat migrasi baru setelah mengubah `app/models.py`:

```bash
.venv/bin/alembic revision --autogenerate -m "deskripsi perubahan"
.venv/bin/alembic upgrade head
.venv/bin/alembic check    # pastikan model dan migrasi sinkron
```

## Konfigurasi

Semua dibaca dari environment variable; file `.env` (jangan di-commit) dipakai sebagai nilai
bawaan saat menjalankan lokal. Nilai environment variable menang atas `.env`.

| Variable | Wajib | Bawaan | Keterangan |
| --- | --- | --- | --- |
| `DATABASE_URL` | ✓ | — | PostgreSQL. `postgres://` / `postgresql://` juga diterima. |
| `ADMIN_USERNAME` | ✓ | — | Username login admin. |
| `ADMIN_PASSWORD` | ✓ | — | Password login admin. Ganti = semua sesi berakhir. |
| `SECRET_KEY` | ✓ | — | Kunci penandatanganan cookie sesi (≥ 32 karakter, acak). |
| `SITE_NAME` | | `Uptime Monitor` | Judul di halaman. |
| `LOG_LEVEL` | | `INFO` | `DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`. |
| `SESSION_TTL_HOURS` | | `12` | Umur sesi admin sejak login. |
| `SESSION_COOKIE_SECURE` | | `false` | Set `true` bila hanya diakses lewat HTTPS. |
| `MAX_TARGETS` | | `20` | Batas jumlah target (menjaga jumlah label metrics). |
| `ALLOW_PRIVATE_NETWORKS` | | `false` | `true` = boleh memantau localhost/IP privat. |
| `CHECK_CONCURRENCY` | | `5` | Berapa target dicek bersamaan. |
| `RETENTION_DAYS` | | `30` | Hapus hasil cek lebih tua dari N hari; `0` = tidak pernah. |
| `NOTIFY_TELEGRAM_BOT_TOKEN` | | kosong | Token bot dari [@BotFather](https://t.me/BotFather). |
| `NOTIFY_TELEGRAM_CHAT_ID` | | kosong | Chat ID tujuan (lihat bawah). |
| `NOTIFY_DISCORD_WEBHOOK_URL` | | kosong | Webhook: Server Settings → Integrations → Webhooks. |

Telegram dan Discord boleh dipasang sekaligus; kosong semua = tanpa notifikasi. Untuk mendapat
chat ID: kirim satu pesan ke bot Anda, lalu buka
`https://api.telegram.org/bot<TOKEN>/getUpdates` dan cari `"chat":{"id":...}`.

## Endpoint

| Method | Path | Akses | Fungsi |
| --- | --- | --- | --- |
| GET | `/` | publik | Halaman status (polling tiap 30 detik via HTMX). |
| GET | `/targets/{id}` | publik | Detail target: grafik 24 jam, insiden, riwayat cek. |
| GET | `/targets/{id}/badge.svg` | publik | Badge SVG: `![status](…/targets/1/badge.svg)`. |
| GET | `/health` | internal | 200 bila app dan database sehat, selain itu 503. |
| GET | `/metrics` | internal | Metrics Prometheus (jangan diekspos ke publik). |
| GET/POST | `/login`, `/logout` | publik | Autentikasi admin (10 gagal per IP per 5 menit → 429). |
| GET | `/admin/targets` | admin | Kelola target. |
| POST/PUT/DELETE | `/admin/targets[/{id}]` | admin | Tambah/ubah/hapus (form HTMX + token CSRF). |

`/metrics` dan `/health` memang "internal": blokir keduanya di reverse proxy agar tidak
terbaca dari internet.

## Metrics

| Metric | Tipe | Label | Keterangan |
| --- | --- | --- | --- |
| `monitor_target_up` | gauge | `target` | 1 UP, 0 DOWN (hasil cek terakhir; target dijeda tidak ada). |
| `monitor_check_total` | counter | `target`, `result` | Jumlah pengecekan `up`/`down` sejak awal. |
| `monitor_check_duration_seconds` | histogram | `target` | Waktu respons target (detik). |
| `monitor_last_check_timestamp_seconds` | gauge | — | Detik Unix hasil cek terakhir; untuk alert "worker mati". |
| `http_requests_total` | counter | `method`, `path`, `status` | Trafik ke app sendiri. |
| `http_request_duration_seconds` | histogram | `path` | Latensi app sendiri. |

Di Linux ada juga `process_*` (CPU/memori proses) dan `python_info`. Label `path` memakai pola
rute (`/targets/{target_id}`), bukan path asli, supaya jumlah label tetap terkendali.

Contoh PromQL:

```promql
# persentase UP tiap target dalam 24 jam
1 - (sum by (target) (increase(monitor_check_total{result="down"}[24h]))
   / sum by (target) (increase(monitor_check_total[24h])))

# latensi p90 target
histogram_quantile(0.9, sum by (le, target) (rate(monitor_check_duration_seconds_bucket[5m])))

# worker tidak mengecek apa pun selama 2 menit
time() - monitor_last_check_timestamp_seconds > 120
```

## Struktur repo

```
uptime-monitor/
├── app/
│   ├── main.py           # app factory, semua rute, penangan error
│   ├── worker.py         # loop pengecekan, penjadwalan, advisory lock, SIGTERM
│   ├── checker.py        # pengecekan satu URL + pencegahan alamat internal
│   ├── service.py        # baca/tulis data (hasil cek, insiden, metrics, kueri halaman)
│   ├── models.py         # model SQLAlchemy (targets, check_results, incidents, check_stats)
│   ├── db.py             # engine + session factory
│   ├── metrics.py        # definisi metrics Prometheus + collector dari database
│   ├── middleware.py     # metrics http_* dan header keamanan
│   ├── security.py       # sesi admin, CSRF, pembatas login
│   ├── config.py         # baca environment variable
│   ├── notifier.py       # Telegram / Discord
│   ├── forms.py, badge.py, formatting.py, logging_setup.py
│   ├── static/           # CSS, JS kecil, htmx (vendored, tanpa CDN)
│   └── templates/        # Jinja2 (halaman status, detail, login, admin, error)
├── migrations/           # Alembic (async, URL dari environment variable)
├── tests/                # pytest: checker, service, admin, halaman publik, worker, notifier, config
├── alembic.ini
├── requirements.txt      # runtime, versi terkunci
├── requirements-dev.txt  # + pytest, ruff
└── .env.example
```

## Catatan operasi

- **Log**: satu baris JSON per event ke stdout (app dan worker), termasuk log akses uvicorn.
  Secret (password admin, token bot, URL database) selalu tersamar atau tidak dicetak.
- **Graceful shutdown**: SIGTERM/SIGINT → worker menunggu pengecekan berjalan selesai (maks 10
  detik) lalu keluar kode 0; uvicorn menunggu request berjalan.
- **Stateless**: tidak ada state di memori yang penting (kecuali pembatas login, yang boleh hilang
  saat restart). App dan worker bisa dijalankan ulang kapan saja; database kosong cukup dengan
  `alembic upgrade head`.
- **Data**: hasil cek lebih tua dari `RETENTION_DAYS` dihapus worker tiap jam; insiden dan
  penghitung metrics disimpan terus (kecil). Menghapus target menghapus riwayatnya (cascade).
- **Keamanan dasar**: password admin dibandingkan konstan-waktu; sesi ditandatangani
  `SECRET_KEY` (HttpOnly, SameSite=Lax, opsional Secure); semua aksi admin butuh token CSRF;
  login dibatasi per IP; header keamanan + CSP ketat di semua respons; input URL divalidasi dan
  alamat internal diblokir (lihat keputusan desain). Token CSRF untuk aksi admin dikirim sebagai
  header `X-CSRF-Token` (htmx memakai parameter URL untuk request `DELETE`, dan token tidak boleh
  pernah muncul di URL).
- **Ukuran**: app + worker + database nyaman di ±512 MB RAM untuk ≤ 20 target.

Yang tidak termasuk dalam repo ini (sesuai PRD): Dockerfile, Docker Compose, pipeline CI/CD,
deployment, dan stack Prometheus/Grafana — aplikasi hanya menyediakan `/health` dan `/metrics`.
