# Uptime Monitor

Website sederhana untuk mengecek apakah website atau API lain sedang hidup atau mati.

Kamu tinggal menambahkan URL yang mau dipantau. Worker akan mengeceknya secara berkala, hasilnya
disimpan di PostgreSQL, lalu ditampilkan di halaman status publik. Kalau ada target yang mati
atau pulih, aplikasi bisa mengirim notifikasi ke Telegram atau Discord. Aplikasi ini juga punya
endpoint `/metrics` dalam format Prometheus.

Dibuat berdasarkan [PRD Uptime Monitor](PRD%20Uptime%20Monitor%20(Aplikasi%20Web).md).

**Teknologi:** Python 3.12, FastAPI, Jinja2 + HTMX (tanpa build frontend), PostgreSQL 16,
SQLAlchemy + Alembic, `prometheus-client`, pytest, ruff. Dijalankan dengan Docker Compose.

## Isi

- [Fitur](#fitur)
- [Cara kerjanya](#cara-kerjanya)
- [Menjalankan dengan Docker Compose](#menjalankan-dengan-docker-compose)
- [Menjalankan tanpa Docker](#menjalankan-tanpa-docker)
- [Test dan lint](#test-dan-lint)
- [Konfigurasi](#konfigurasi)
- [Endpoint](#endpoint)
- [Metrics](#metrics)
- [Keputusan desain](#keputusan-desain)
- [Struktur repo](#struktur-repo)
- [Catatan operasi dan keamanan](#catatan-operasi-dan-keamanan)
- [Yang belum ada](#yang-belum-ada)

## Fitur

- **Login admin.** Username dan password diambil dari environment variable. Sesi memakai cookie
  yang ditandatangani.
- **Kelola target.** Tambah, ubah, hapus, atau jeda target. Setiap target punya nama, URL,
  interval (minimal 30 detik), timeout, dan kode status yang diharapkan.
- **Worker pengecek.** Semua target aktif dicek secara paralel, dengan batas jumlah yang bisa
  diatur (`CHECK_CONCURRENCY`) dan timeout yang ketat.
- **Halaman status publik.** Muat ulang otomatis tiap 30 detik lewat HTMX. Ada juga halaman
  detail per target: uptime 24 jam, grafik waktu respons 24 jam (SVG biasa, tanpa library
  grafik), riwayat insiden, dan riwayat pengecekan.
- **Notifikasi.** Telegram dan/atau Discord, satu pesan setiap target mati atau pulih.
- **`/health` dan `/metrics`.** Siap dipakai Prometheus.
- **Pembersihan otomatis.** Hasil pengecekan yang lebih tua dari `RETENTION_DAYS` dihapus.
- **Badge SVG** per target, bisa ditempel di README.

## Cara kerjanya

```
Pengunjung / Admin ──> App (FastAPI) ──> PostgreSQL
                             ▲                ▲
Worker ──── cek target ──────┘  simpan hasil ──┘

Prometheus ──scrape──> App /metrics
```

App dan worker memakai kode yang sama, tinggal beda perintah awalnya. Semua data ada di database,
jadi keduanya bisa dimatikan dan dinyalakan lagi kapan saja.

## Menjalankan dengan Docker Compose

Cara paling gampang. Kamu hanya butuh Docker (dengan Compose v2). Tidak perlu install Python atau
PostgreSQL di komputermu.

```bash
cp .env.example .env
# isi ADMIN_PASSWORD, SECRET_KEY, dan POSTGRES_PASSWORD (lihat di bawah)
docker compose up --build -d
docker compose ps
```

Cara membuat nilai acaknya:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # untuk SECRET_KEY
openssl rand -hex 16                                            # untuk POSTGRES_PASSWORD
```

Pakai password database yang hanya berisi huruf dan angka (hasil `openssl rand -hex` sudah
aman). Karakter seperti `@` atau `/` bisa merusak `DATABASE_URL`.

Setelah jalan, buka <http://localhost:8000>, klik **Masuk**, lalu tambahkan target.

### Urutan jalannya

```
db (harus sehat) ──> migrate (alembic upgrade head, lalu selesai) ──> app + worker
```

Status yang normal di `docker compose ps -a`:

| Service | Status |
| --- | --- |
| `db` | Up (healthy) |
| `migrate` | Exited (0). Ini normal, tugasnya cuma sekali jalan. |
| `app` | Up (healthy) |
| `worker` | Up |

### Perintah yang sering dipakai

```bash
docker compose logs -f worker   # ikuti log worker
docker compose logs --tail=50 app
docker compose down             # hentikan, data database TETAP ADA
docker compose down -v          # hentikan dan HAPUS data database
```

### Hal yang perlu diingat

- Di dalam Compose, `DATABASE_URL` disusun otomatis dari `POSTGRES_*` dengan host `db`. Jadi
  `DATABASE_URL` di `.env` (yang memakai `localhost`) tidak dipakai di sini. Nilai itu hanya untuk
  [menjalankan tanpa Docker](#menjalankan-tanpa-docker).
- Password database hanya dipakai saat volume dibuat pertama kali. Kalau kamu mengganti
  `POSTGRES_PASSWORD` setelahnya, jalankan `docker compose down -v` dulu (data akan hilang).
- Compose membuka port `8000` ke semua jaringan. Itu tidak masalah di laptop, tapi di server
  ubah menjadi `127.0.0.1:8000:8000` dan taruh di belakang reverse proxy yang memblokir
  `/metrics` dan `/health`.
- Image-nya sekitar 320 MB di disk (sekitar 70 MB saat dikirim ke registry), dan berjalan sebagai
  user biasa (non-root).

## Menjalankan tanpa Docker

Cara ini berguna kalau kamu mau mengembangkan kode sambil melihat hasilnya langsung.

Yang dibutuhkan: **Python 3.12** dan **PostgreSQL 16**. Di macOS: `brew install python@3.12`.
PostgreSQL paling gampang dijalankan lewat Docker (langkah 1).

1. **Jalankan database** (atau pakai PostgreSQL lain, lalu sesuaikan `DATABASE_URL`):

   ```bash
   docker run -d --name uptime-monitor-db \
     -e POSTGRES_USER=uptime -e POSTGRES_PASSWORD=uptime -e POSTGRES_DB=uptime \
     -p 5432:5432 -v uptime-monitor-pgdata:/var/lib/postgresql/data \
     postgres:16
   # database terpisah untuk pytest:
   docker exec uptime-monitor-db psql -U uptime -d uptime \
     -c "CREATE DATABASE uptime_test OWNER uptime;"
   ```

2. **Buat virtualenv dan install dependency** (versinya sudah dikunci di `requirements*.txt`):

   ```bash
   python3.12 -m venv .venv
   .venv/bin/pip install -r requirements-dev.txt   # runtime + test + lint
   ```

3. **Atur konfigurasi.** Salin contoh lalu isi 4 nilai wajib (`DATABASE_URL`, `ADMIN_USERNAME`,
   `ADMIN_PASSWORD`, `SECRET_KEY`):

   ```bash
   cp .env.example .env
   .venv/bin/python -c "import secrets; print(secrets.token_urlsafe(48))"   # untuk SECRET_KEY
   ```

4. **Buat tabel di database** (database boleh kosong):

   ```bash
   .venv/bin/alembic upgrade head
   ```

5. **Jalankan app dan worker** di dua terminal (keduanya membaca `.env`):

   ```bash
   .venv/bin/uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000
   .venv/bin/python -m app.worker
   ```

6. Buka <http://localhost:8000>, masuk, lalu tambah target. Worker akan mengecek target baru
   dalam sekitar satu detik.

Untuk berhenti, tekan `Ctrl+C` di tiap terminal. Setelah Docker restart, nyalakan lagi databasenya
dengan `docker start uptime-monitor-db`.

> Jangan jalankan cara ini bersamaan dengan Docker Compose. Keduanya sama-sama memakai port 8000.

## Test dan lint

```bash
.venv/bin/pytest            # 170+ test, butuh database uptime_test (langkah 1 di atas)
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Kalau kamu mengubah `app/models.py`, buat migrasi baru:

```bash
.venv/bin/alembic revision --autogenerate -m "deskripsi perubahan"
.venv/bin/alembic upgrade head
.venv/bin/alembic check    # pastikan model dan migrasi sinkron
```

## Konfigurasi

Semua konfigurasi dibaca dari environment variable. File `.env` (jangan di-commit) hanya jadi
nilai bawaan. Kalau ada yang sama, environment variable yang menang.

| Variable | Wajib | Bawaan | Keterangan |
| --- | --- | --- | --- |
| `DATABASE_URL` | ✓ | — | URL PostgreSQL. Format `postgres://` atau `postgresql://` juga diterima. Di Compose, ini disusun otomatis. |
| `ADMIN_USERNAME` | ✓ | — | Username login admin. |
| `ADMIN_PASSWORD` | ✓ | — | Password login admin. Kalau diganti, semua sesi yang sedang login berakhir. |
| `SECRET_KEY` | ✓ | — | Kunci untuk menandatangani cookie sesi. Minimal 32 karakter dan acak. |
| `POSTGRES_USER` | Compose | — | Dipakai Compose untuk membuat database dan menyusun `DATABASE_URL`. |
| `POSTGRES_PASSWORD` | Compose | — | Pakai huruf dan angka saja. Hanya berlaku saat volume dibuat pertama kali. |
| `POSTGRES_DB` | Compose | — | Nama database. |
| `SITE_NAME` | | `Uptime Monitor` | Judul di halaman. |
| `LOG_LEVEL` | | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, atau `CRITICAL`. |
| `SESSION_TTL_HOURS` | | `12` | Berapa jam sesi admin berlaku setelah login. |
| `SESSION_COOKIE_SECURE` | | `false` | Ubah ke `true` kalau aplikasi hanya diakses lewat HTTPS. |
| `MAX_TARGETS` | | `20` | Batas jumlah target. |
| `ALLOW_PRIVATE_NETWORKS` | | `false` | `true` = boleh memantau localhost atau IP privat. |
| `CHECK_CONCURRENCY` | | `5` | Berapa target yang dicek bersamaan. |
| `RETENTION_DAYS` | | `30` | Hapus hasil cek yang lebih tua dari N hari. `0` = tidak pernah dihapus. |
| `NOTIFY_TELEGRAM_BOT_TOKEN` | | kosong | Token bot dari [@BotFather](https://t.me/BotFather). |
| `NOTIFY_TELEGRAM_CHAT_ID` | | kosong | ID chat tujuan notifikasi (cara mendapatkannya ada di bawah). |
| `NOTIFY_DISCORD_WEBHOOK_URL` | | kosong | Webhook Discord: Server Settings → Integrations → Webhooks. |

Telegram dan Discord boleh dipakai bersamaan. Kalau semuanya kosong, notifikasi tidak dikirim.

Cara mendapatkan chat ID Telegram: kirim satu pesan ke botmu, lalu buka
`https://api.telegram.org/bot<TOKEN>/getUpdates` dan cari `"chat":{"id":...}`.

## Endpoint

| Method | Path | Akses | Fungsi |
| --- | --- | --- | --- |
| GET | `/` | publik | Halaman status (update tiap 30 detik lewat HTMX). |
| GET | `/targets/{id}` | publik | Detail target: grafik 24 jam, insiden, riwayat cek. |
| GET | `/targets/{id}/badge.svg` | publik | Badge SVG, contoh: `![status](…/targets/1/badge.svg)`. |
| GET | `/health` | internal | 200 kalau app dan database sehat, selain itu 503. |
| GET | `/metrics` | internal | Metrics Prometheus. Jangan diekspos ke internet. |
| GET/POST | `/login`, `/logout` | publik | Login admin. 10 kali gagal per IP dalam 5 menit akan kena 429. |
| GET | `/admin/targets` | admin | Halaman kelola target. |
| POST/PUT/DELETE | `/admin/targets[/{id}]` | admin | Tambah, ubah, hapus (form HTMX + token CSRF). |

`/health` dan `/metrics` memang untuk pemakaian internal. Blokir keduanya di reverse proxy supaya
tidak bisa dibaca dari internet.

## Metrics

| Metric | Tipe | Label | Keterangan |
| --- | --- | --- | --- |
| `monitor_target_up` | gauge | `target` | 1 = UP, 0 = DOWN (dari cek terakhir). Target yang dijeda tidak muncul. |
| `monitor_check_total` | counter | `target`, `result` | Jumlah pengecekan `up` dan `down` sejak awal. |
| `monitor_check_duration_seconds` | histogram | `target` | Waktu respons target (detik). |
| `monitor_last_check_timestamp_seconds` | gauge | — | Waktu cek terakhir (detik Unix). Berguna untuk alert "worker mati". |
| `http_requests_total` | counter | `method`, `path`, `status` | Trafik ke app. |
| `http_request_duration_seconds` | histogram | `path` | Kecepatan respons app. |

Di Linux, ada juga metrics `process_*` (CPU dan memori) dan `python_info`. Label `path` memakai
pola rute seperti `/targets/{target_id}`, bukan path aslinya, supaya jumlah label tidak
membengkak.

Contoh query PromQL:

```promql
# persentase UP tiap target dalam 24 jam
1 - (sum by (target) (increase(monitor_check_total{result="down"}[24h]))
   / sum by (target) (increase(monitor_check_total[24h])))

# waktu respons p90 tiap target
histogram_quantile(0.9, sum by (le, target) (rate(monitor_check_duration_seconds_bucket[5m])))

# worker tidak mengecek apa pun selama 2 menit
time() - monitor_last_check_timestamp_seconds > 120
```

## Keputusan desain

Beberapa hal yang sengaja dibuat begini, dan alasannya:

- **Redirect tidak diikuti.** Target dianggap UP kalau URL itu sendiri membalas dengan kode
  status yang diharapkan. Jadi `302` ke halaman login dianggap DOWN (kecuali kamu mengisi
  `expected_status` dengan 302). Ini lebih jujur, dan sekaligus menutup celah SSRF lewat redirect.
- **Alamat internal ditolak secara bawaan.** Nama host diperiksa lewat DNS saat disimpan dan setiap
  kali dicek. Kalau ada hasil yang bukan alamat publik (localhost, privat, link-local, reserved,
  multicast), pengecekan dibatalkan tanpa mengirim apa pun. Koneksi dibuat ke IP yang sudah
  divalidasi (Host dan SNI tetap memakai nama asli), jadi DNS tidak bisa tiba-tiba mengarah ke
  alamat internal di antara validasi dan koneksi (DNS rebinding). Mau memantau host internal?
  Set `ALLOW_PRIVATE_NETWORKS=true`.
- **Metrics `monitor_*` dihitung dari database.** App dan worker adalah proses terpisah, jadi
  penghitung di memori worker tidak terlihat oleh app. Karena itu penghitung kumulatif disimpan di
  tabel `check_stats` (tidak ikut dibersihkan), dan app membacanya setiap `/metrics` di-scrape.
  Hasilnya counter Prometheus tidak pernah turun walau data lama dihapus.
- **Satu worker per database.** Saat mulai, worker mengambil advisory lock PostgreSQL. Worker
  kedua langsung keluar dengan kode 1, supaya tidak ada pengecekan dan notifikasi ganda.
- **Insiden.** Dibuka saat target tercatat DOWN dan belum ada insiden terbuka. Ditutup saat target
  tercatat UP atau saat dijeda. Database menjamin paling banyak satu insiden terbuka per target.
- **Halaman publik tidak menampilkan URL target**, karena URL bisa berisi token di query string.
- **CSP ketat, tanpa script atau style inline.** Semua aset (htmx, CSS, JS kecil) dilayani dari
  `/static`, tanpa CDN.

## Struktur repo

```
uptime-monitor/
├── app/
│   ├── main.py           # app factory, semua rute, penangan error
│   ├── worker.py         # loop pengecekan, jadwal, advisory lock, SIGTERM
│   ├── checker.py        # cek satu URL + pencegahan alamat internal
│   ├── service.py        # baca/tulis data (hasil cek, insiden, metrics, kueri halaman)
│   ├── models.py         # model SQLAlchemy (targets, check_results, incidents, check_stats)
│   ├── db.py             # engine dan session factory
│   ├── metrics.py        # definisi metrics Prometheus + collector dari database
│   ├── middleware.py     # metrics http_* dan header keamanan
│   ├── security.py       # sesi admin, CSRF, pembatas login
│   ├── config.py         # baca environment variable
│   ├── notifier.py       # Telegram dan Discord
│   ├── forms.py, badge.py, formatting.py, logging_setup.py
│   ├── static/           # CSS, JS kecil, htmx (di-vendor, tanpa CDN)
│   └── templates/        # Jinja2 (halaman status, detail, login, admin, error)
├── migrations/           # Alembic (async, URL dari environment variable)
├── tests/                # pytest: checker, service, admin, halaman publik, worker, notifier, config
├── Dockerfile            # multi-stage, berjalan sebagai user non-root
├── docker-compose.yml    # db, migrate, app, worker
├── .dockerignore
├── alembic.ini
├── requirements.txt      # runtime, versi terkunci
├── requirements-dev.txt  # + pytest, ruff
└── .env.example
```

## Catatan operasi dan keamanan

- **Log.** Satu baris JSON per event ke stdout (app dan worker), termasuk log akses uvicorn.
  Secret (password admin, token bot, URL database) selalu disamarkan atau tidak dicetak.
- **Berhenti dengan rapi.** Saat menerima SIGTERM atau SIGINT, worker menunggu pengecekan yang
  sedang jalan selesai (maksimal 10 detik) lalu keluar dengan kode 0. Uvicorn menunggu request
  yang sedang berjalan.
- **Stateless.** Tidak ada state penting di memori (kecuali pembatas login, yang boleh hilang
  saat restart). Database kosong cukup disiapkan dengan `alembic upgrade head`.
- **Data.** Hasil cek yang lebih tua dari `RETENTION_DAYS` dihapus worker tiap jam. Insiden dan
  penghitung metrics disimpan terus (ukurannya kecil). Menghapus target ikut menghapus
  riwayatnya.
- **Keamanan dasar.**
  - Password admin dibandingkan dengan cara yang tahan serangan waktu (constant-time).
  - Sesi ditandatangani `SECRET_KEY` (HttpOnly, SameSite=Lax, dan Secure kalau diaktifkan).
  - Semua aksi admin butuh token CSRF, dikirim lewat header `X-CSRF-Token`. Token tidak boleh
    muncul di URL (karena itu htmx memakai parameter khusus untuk request `DELETE`).
  - Login dibatasi per IP, dan semua respons membawa header keamanan serta CSP yang ketat.
  - URL target divalidasi dan alamat internal diblokir (lihat [Keputusan desain](#keputusan-desain)).
- **Rahasia.** Jangan commit `.env`. Kalau ada secret yang sempat terkirim ke tempat umum
  (chat, issue, log), anggap sudah bocor dan ganti.
- **Ukuran.** App, worker, dan database cukup di sekitar 512 MB RAM untuk maksimal 20 target.

## Yang belum ada

Sesuai PRD, hal-hal ini dikerjakan terpisah dan belum ada di repo ini:

- Pipeline CI/CD (GitHub Actions)
- Deployment ke server
- Stack Prometheus, Grafana, dan Alertmanager. Aplikasi hanya menyediakan `/health` dan
  `/metrics`.