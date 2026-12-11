# SPX Express Share AT Automation & AI Operations Assistant

Aplikasi desktop berbasis Python (`pywebview`) untuk mengotomatisasi pemrosesan data tugas kurir (CSV), pencocokan nama berbasis fuzzy matching (`rapidfuzz`), pelacakan progres per trip/status (`daily_stats.json`), pengiriman notifikasi webhook dengan mode simulasi (`Dry Run`), serta asisten tanya-jawab operasional berbasis LLM (`OTAK AI`).

> **Catatan Portfolio:** Seluruh nama personel, ID/endpoint eksternal, dan contoh data pada repository ini menggunakan data fiktif/sintetis untuk keperluan demonstrasi teknis.

## Fitur Utama

- **Pemrosesan CSV & Filter Status:** Membaca file tugas CSV secara otomatis atau manual, mengelompokkan status (`Processed`, `Assigned`, `Partially Assigned`, `Complete`, dll.), serta mencegah penghitungan ulang file identik sebagai trip baru.
- **Fuzzy Name Matching:** Menyelaraskan variasi penulisan nama operator/driver menggunakan `rapidfuzz` (`token_sort_ratio` dengan ambang batas yang dapat diatur).
- **Mode Pengiriman Aman (`Dry Run` & Konfirmasi):** Mendukung pengiriman per kategori, per kurir terpilih, atau seluruh kurir, lengkap dengan `Dry Run` (simulasi tanpa kirim) dan dialog konfirmasi sebelum pengiriman live.
- **Workload Equalizer:** Memantau selisih beban paket antar unit/kelompok untuk membantu pemerataan alokasi.
- **Otak AI Berbasis Data Deterministik:** Seluruh perhitungan jumlah tugas, paket, dan selisih dihitung di Python (`build_brain_context`), sementara LLM bertugas menyusun penjelasan natural berdasarkan konteks terhitung tersebut. Mendukung endpoint OpenAI-compatible maupun proxy/gateway lokal.

## Arsitektur Singkat

1. **Ingestion & State Layer:** Memuat CSV terbaru/terpilih, menormalisasi nama dan status, lalu menyimpan riwayat harian ke `daily_stats.json`.
2. **Matching & Dispatch Layer:** Mencocokkan nama dengan pemetaan di `master_courier.json` dan mengirim payload ke webhook target (atau mencetak pratinjau saat `Dry Run`).
3. **Deterministic Context + LLM Layer:** Menghasilkan ringkasan angka yang sudah divalidasi Python sebelum memanggil endpoint `/chat/completions`.
4. **Desktop UI (`pywebview`):** Antarmuka kontrol, grafik distribusi per trip/status, equalizer beban, log terminal, dan tab tanya-jawab AI.

## Tangkapan Layar Antarmuka

![Tampilan Utama & Distribusi Rider](assets/UI-rider-overview.jpeg)
![Distribusi Driver & Driver Equalizer](assets/UI-driver-equalizer.jpeg)

## Cara Menjalankan (Lokal)

### 1. Ambil Repository dan Masuk ke Folder Project
```bash
git clone https://github.com/Sucipto666/SPX-Express-Share-AT-Automation-AI-Operations-Assistant.git
cd SPX-Express-Share-AT-Automation-AI-Operations-Assistant
```

### 2. Buat Virtual Environment dan Install Dependensi
```bash
python -m venv .venv
# Aktifkan di Windows (PowerShell):
.venv\Scripts\Activate.ps1
# Atau aktifkan di macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 3. Siapkan File Konfigurasi Lokal
Salin file contoh mapping kurir agar data lokal kamu terpisah dari repository (karena `master_courier.json` diabaikan oleh `.gitignore`):
```bash
# Windows (PowerShell):
Copy-Item master_courier.example.json master_courier.json
# macOS/Linux:
# cp master_courier.example.json master_courier.json
```
Sesuaikan isi `master_courier.json` serta pengaturan webhook / endpoint LLM sesuai kebutuhan lokal kamu.

### 4. Jalankan Aplikasi
```bash
python app.py
```
Untuk pengujian awal yang aman tanpa mengirim data ke tujuan asli, gunakan file contoh `docs/sample_assignment_task.csv` dan aktifkan mode **Dry Run** di antarmuka aplikasi.
