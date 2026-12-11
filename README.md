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

## Cara Menjalankan (Lokal)

1. **Clone repository dan masuk ke folder project:**
   ```bash
   git clone <URL_REPO_KAMU>
   cd <NAMA_FOLDER_REPO>