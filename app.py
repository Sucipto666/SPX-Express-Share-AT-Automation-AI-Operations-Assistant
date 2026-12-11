import os
import sys
import re
import csv
import json
import time
import threading
from datetime import datetime
from collections import defaultdict

import requests
from rapidfuzz import process, fuzz

import webview

# Skor minimal fuzzy match (0-100) untuk menoleransi typo penulisan nama.
MATCH_THRESHOLD = 90

# Pengaturan model bahasa (dapat ditimpa melalui master_courier.json atau environment variable).
# Contoh gateway lokal: "http://localhost:3001/v1"
LLM_BASE_URL = "https://integrate.api.nvidia.com/v1"
LLM_MODEL = "nvidia/nemotron-3-ultra-550b-a55b"

# Konfigurasi kelompok driver & palet warna (contoh data fiktif untuk portfolio)
DRIVER_GROUPS = [
    {
        "name": "Kelompok 1",
        "accent": "#00b4d8",
        "shades": ["#0077b6", "#00b4d8", "#90e0ef", "#48cae4", "#0096c7", "#b6ebf2"],
        "members": ["DRIVER ONE", "DRIVER TWO", "DRIVER THREE"],
    },
    {
        "name": "Kelompok 2",
        "accent": "#ff4d6d",
        "shades": ["#a4133c", "#ff4d6d", "#ff8fa3", "#c9184a", "#ff758f", "#f9afbe"],
        "members": ["DRIVER FOUR", "DRIVER FIVE"],
    },
    {
        "name": "Kelompok 3",
        "accent": "#70e000",
        "shades": ["#008000", "#70e000", "#ccff33", "#007200", "#38b000", "#9ef01a"],
        "members": ["DRIVER SIX", "DRIVER SEVEN"],
    },
]

# Opsional: pemetaan Task ID / aturan tambahan untuk konteks status assignment
TASK_STATUS_MAP = {
    # Contoh: "TASK_SAMPLE_001": "Partially Assigned",
}

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))


# ==========================================================
# BAGIAN 1 — LOGIKA PENGIRIMAN TUGAS & PENCARIAN FOLDER DOWNLOADS
# ==========================================================

def get_possible_download_folders():
    """Mengembalikan daftar lokasi folder Downloads yang mungkin di sistem."""
    user_home = os.path.expanduser("~")
    script_drive = os.path.splitdrive(BASE_DIR)[0]

    candidates = [
        os.path.join(user_home, "Downloads"),
        r"D:\Downloads",
        os.path.join(script_drive, os.sep, "Downloads"),
        os.path.abspath(os.path.join(BASE_DIR, "..", "..")),
    ]

    valid_folders = []
    for path in candidates:
        if path and os.path.exists(path) and path not in valid_folders:
            valid_folders.append(path)
    return valid_folders


def get_latest_csv_file():
    """Memindai folder Downloads secara otomatis untuk mencari file CSV assignment_task terbaru."""
    csv_files = []
    for folder_path in get_possible_download_folders():
        try:
            for f in os.listdir(folder_path):
                if f.startswith("~$"):
                    continue
                if f.lower().endswith(".csv") and f.lower().startswith("assignment_task"):
                    csv_files.append(os.path.join(folder_path, f))
        except Exception:
            continue

    if not csv_files:
        return None
    return max(csv_files, key=os.path.getmtime)


def load_master_data():
    json_path = os.path.join(BASE_DIR, "master_courier.json")
    with open(json_path, "r", encoding="utf-8") as f:
        return json.load(f)


def is_processed(status):
    """Aturan status 'processed' / 'diproses' (bukan negasi)."""
    s = str(status).strip().lower()
    return bool(re.search(r"\b(processed|diproses)\b", s)) and not re.search(r"\b(not|belum|tidak)\b", s)


def is_assigned(status):
    """Status 'Assigned' persis (bukan 'Partially Assigned')."""
    return str(status).strip().lower() == "assigned"


def is_complete(status):
    s = str(status).strip().lower()
    return bool(re.search(r"\b(complete|completed|selesai)\b", s)) and not re.search(
        r"\b(incomplete|belum|tidak)\b", s
    )


def normalize_name(name):
    return " ".join(str(name).split()).upper()


def resolve_effective_status(row):
    """Menentukan status efektif baris dari CSV serta aturan turunan assignment."""
    raw_status = str(row.get("Status", "")).strip()
    task_id = str(row.get("Task ID", "")).strip()

    if task_id in TASK_STATUS_MAP and TASK_STATUS_MAP[task_id]:
        return str(TASK_STATUS_MAP[task_id]).strip()

    try:
        num_total = float(row.get("Number of order/TO") or 0)
        num_assigned = float(row.get("Number of assigned orders/TO") or 0)
        if num_total > 0 and 0 < num_assigned < num_total and raw_status.lower() not in ("complete", "processed"):
            return "Partially Assigned"
    except Exception:
        pass

    return raw_status if raw_status else "Unknown"


def empty_status_filter():
    """Bentuk data kosong untuk filter status saat awal atau saat CSV gagal dibaca."""
    return {
        "statuses": [],
        "riders_by_status": {},
        "drivers_by_status": {},
        "packages_by_status": {},
    }


def extract_status_breakdown(file_path):
    """Mengelompokkan baris/item per status dari CSV untuk keperluan filter status."""
    by_status_riders = defaultdict(lambda: defaultdict(int))
    by_status_drivers = defaultdict(lambda: defaultdict(int))
    by_status_packages = defaultdict(list)
    status_order = []

    with open(file_path, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            st = resolve_effective_status(row)
            if st not in status_order:
                status_order.append(st)

            driver_name = normalize_name(row.get("Driver name", ""))
            wheel_type = str(row.get("Final Wheel Type", "")).strip().upper()
            tracking_num = str(row.get("Tracking num", "") or row.get("SPX tracking num", "")).strip()
            task_id = str(row.get("Task ID", "")).strip()

            display_driver = driver_name if driver_name and driver_name != "NAN" else "BELUM ASSIGNED"

            if driver_name and driver_name != "NAN":
                if "4WH" in wheel_type:
                    by_status_drivers[st][driver_name] += 1
                else:
                    by_status_riders[st][driver_name] += 1

            if len(by_status_packages[st]) < 1500:
                by_status_packages[st].append({
                    "tracking": tracking_num or "-",
                    "task_id": task_id or "-",
                    "driver": display_driver,
                    "wheel": wheel_type or "-",
                    "status": st,
                })

    preferred = ["Processed", "Complete", "Assigned", "Partially Assigned", "Pre Allocate", "Created"]
    ordered_statuses = [s for s in preferred if s in status_order] + [
        s for s in status_order if s not in preferred
    ]

    return {
        "statuses": ordered_statuses,
        "riders_by_status": {k: dict(v) for k, v in by_status_riders.items()},
        "drivers_by_status": {k: dict(v) for k, v in by_status_drivers.items()},
        "packages_by_status": {k: v for k, v in by_status_packages.items()},
    }


def process_dispatch_csv(file_path):
    driver_tasks = defaultdict(list)
    seen_records = set()

    with open(file_path, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if is_processed(row.get("Status", "")):
                task_id = str(row.get("Task ID", "")).strip()
                driver_name = normalize_name(row.get("Driver name", ""))

                record_key = f"{driver_name}_{task_id}"
                if task_id and driver_name and record_key not in seen_records:
                    seen_records.add(record_key)
                    driver_tasks[driver_name].append(task_id)

    return driver_tasks


def get_courier_info(driver_name, master):
    """
    Mencari ID mention dan nama kurir (exact match dulu, lalu fuzzy match) dari kategori RIDER & DRIVER.
    Mengembalikan (mention_id, nama, skor).
    """
    all_mappings = {}
    for category in ["RIDER", "DRIVER"]:
        all_mappings.update(master.get(category, {}))

    clean_name = driver_name.strip().upper()
    candidates = list(all_mappings.keys())

    if not candidates:
        return None, clean_name, 0

    if clean_name in all_mappings:
        tag_str = all_mappings[clean_name]
        for attr in ('entity_id="', 'seatalk_id="'):
            if attr in tag_str:
                return tag_str.split(attr)[1].split('"')[0], clean_name, 100

    match = process.extractOne(clean_name, candidates, scorer=fuzz.token_sort_ratio)

    if match:
        best_match_name, score, _ = match
        if score >= MATCH_THRESHOLD:
            tag_str = all_mappings[best_match_name]
            for attr in ('entity_id="', 'seatalk_id="'):
                if attr in tag_str:
                    mention_id = tag_str.split(attr)[1].split('"')[0]
                    return mention_id, best_match_name, score

    return None, clean_name, 0


def select_tasks(mode, all_driver_tasks, master, selected_names=()):
    """Memilih kurir yang akan diproses sesuai mode 1-4."""
    if mode == "4":
        return dict(all_driver_tasks)

    if mode in ("1", "2"):
        cat_key = {"1": "RIDER", "2": "DRIVER"}[mode]
        category_members = master.get(cat_key, {}).keys()
        result = {}
        for d_name, t_list in all_driver_tasks.items():
            _, clean_name, _ = get_courier_info(d_name, master)
            if clean_name in category_members:
                result[d_name] = t_list
        return result

    if mode == "3":
        return {n: all_driver_tasks[n] for n in selected_names if n in all_driver_tasks}

    return {}


def send_to_webhook(mention_id, driver_name, task_list, webhook_url, dry_run, log):
    """Mengembalikan True jika berhasil/simulasi berhasil, False jika gagal."""
    headers = {"Content-Type": "application/json"}
    task_format = "\n".join([f"{tid}" for tid in task_list])

    if mention_id:
        mention_tag = f'<mention-tag entity_id="{mention_id}"/>'
        content = f"{mention_tag}{task_format}"
        text_body = {"content": content, "mentioned_list": [mention_id]}
    else:
        content = f"@{driver_name}\n{task_format}"
        text_body = {"content": content}

    payload = {"tag": "text", "text": text_body}

    if dry_run:
        log(f"--- [DRY RUN] {driver_name} ({len(task_list)} tugas) ---\n{content}\n")
        return True

    try:
        response = requests.post(webhook_url, json=payload, headers=headers, timeout=10)
        if response.status_code == 200:
            log(f"  ✅ {driver_name}: Berhasil terkirim.")
            return True
        log(f"  ⚠️ {driver_name} gagal. Status: {response.status_code}, Respon: {response.text}")
    except Exception as e:
        log(f"  ❌ {driver_name} error: {e}")
    return False


def send_live_report(driver_tasks, master, dry_run, log):
    webhook_url = master.get("WEBHOOK_URL")
    if not webhook_url:
        log("❌ WEBHOOK_URL tidak ditemukan di master_courier.json!")
        return

    mode_teks = "DRY RUN (tidak dikirim)" if dry_run else "KIRIM LIVE"
    log(f"🚀 Memulai pengiriman tugas ke webhook ({len(driver_tasks)} kurir) - {mode_teks}")

    sukses, gagal, tidak_ketemu = 0, [], []
    for driver_name, task_list in driver_tasks.items():
        mention_id, clean_name, skor = get_courier_info(driver_name, master)
        if not mention_id:
            tidak_ketemu.append(driver_name)
        elif skor < 100:
            log(f"  🔎 '{driver_name}' dipetakan ke '{clean_name}' (skor {skor:.0f})")
        if send_to_webhook(mention_id, clean_name, task_list, webhook_url, dry_run, log):
            sukses += 1
        else:
            gagal.append(driver_name)
        if not dry_run:
            time.sleep(0.5)

    total_tasks = sum(len(t) for t in driver_tasks.values())
    log(f"📊 Kurir: {len(driver_tasks)} | Tugas: {total_tasks} | Berhasil: {sukses} | Gagal: {len(gagal)}")
    if tidak_ketemu:
        log(f"⚠️ Tidak ada di JSON: {tidak_ketemu}")
    if gagal:
        log(f"❌ Gagal kirim: {gagal}")


# ==========================================================
# BAGIAN 1B — STATISTIK HARIAN (daily_stats.json) + LOG TUGAS
# ==========================================================

STATS_FILE = os.path.join(BASE_DIR, "daily_stats.json")


def get_today_date():
    return datetime.now().strftime("%Y-%m-%d")


def get_now_timestamp():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def read_all_stats():
    if not os.path.exists(STATS_FILE):
        return {}
    try:
        with open(STATS_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def update_stats_from_csv(filepath, log):
    """Melacak progres tugas per hari (Processed -> Assigned -> Complete) beserta timestamp dan trip."""
    today = get_today_date()
    now_ts = get_now_timestamp()
    data = read_all_stats()
    day = data.setdefault(today, {"trip_count": 0})
    registry = day.setdefault("at_registry", {})

    try:
        st = os.stat(filepath)
        file_sig = f"{os.path.abspath(filepath)}|{st.st_mtime_ns}|{st.st_size}"
    except Exception:
        file_sig = None
    if file_sig and day.get("last_file_sig") == file_sig:
        log("ℹ️ File ini sama dengan yang terakhir dimuat. Tidak dihitung sebagai trip baru.")
        return True

    per_task = {}
    try:
        with open(filepath, mode="r", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                task_id = str(row.get("Task ID", "")).strip()
                name = normalize_name(row.get("Driver name", ""))
                if not task_id or not name or name == "NAN":
                    continue
                wheel = "driver" if "4WH" in str(row.get("Final Wheel Type", "")).upper() else "rider"
                info = per_task.setdefault(
                    task_id,
                    {
                        "driver": name,
                        "wheel": wheel,
                        "processed": 0,
                        "assigned": 0,
                        "complete": 0,
                        "total_rows": 0,
                    },
                )
                info["total_rows"] += 1
                status = row.get("Status", "")
                if is_processed(status):
                    info["processed"] += 1
                elif is_complete(status):
                    info["complete"] += 1
                elif is_assigned(status):
                    info["assigned"] += 1

        day["trip_count"] = day.get("trip_count", 0) + 1
        trip = f"Trip {day['trip_count']}"
        daftar_baru, daftar_assigned, daftar_complete = [], [], []

        for tid, info in per_task.items():
            pkt_count = info["processed"]

            if tid not in registry:
                stage = "Processed"
                assigned_trip = None
                assigned_at = None
                completed_trip = None
                completed_at = None

                comp_pkt = info["complete"] if info["complete"] > 0 else info["total_rows"]
                asg_pkt = info["assigned"] if info["assigned"] > 0 else info["total_rows"]
                if info["complete"] > 0 and info["processed"] == 0:
                    stage = "Complete"
                    completed_trip = trip
                    completed_at = now_ts
                    daftar_complete.append({
                        "at": tid, "driver": info["driver"], "pkt": comp_pkt,
                        "trip": trip, "at_time": now_ts,
                    })
                elif info["assigned"] > 0 and info["processed"] == 0:
                    stage = "Assigned"
                    assigned_trip = trip
                    assigned_at = now_ts
                    daftar_assigned.append({
                        "at": tid, "driver": info["driver"], "pkt": asg_pkt,
                        "trip": trip, "at_time": now_ts,
                    })
                else:
                    daftar_baru.append({
                        "at": tid, "driver": info["driver"], "pkt": pkt_count,
                        "trip": trip, "at_time": now_ts,
                    })

                registry[tid] = {
                    "driver": info["driver"],
                    "wheel": info["wheel"],
                    "pkt": pkt_count,
                    "trip": trip,
                    "processed_at": now_ts,
                    "stage": stage,
                    "assigned_trip": assigned_trip,
                    "assigned_at": assigned_at,
                    "completed_trip": completed_trip,
                    "completed_at": completed_at,
                }
            else:
                rec = registry[tid]
                rec.setdefault("pkt", pkt_count)
                rec.setdefault("stage", "Assigned" if rec.get("assigned_trip") else "Processed")
                rec.setdefault("assigned_at", None)
                rec.setdefault("completed_at", None)

                if info["complete"] > 0 and info["processed"] == 0 and not rec.get("completed_at"):
                    if not rec.get("assigned_at"):
                        rec["assigned_trip"] = rec.get("assigned_trip") or trip
                        rec["assigned_at"] = now_ts
                    rec["stage"] = "Complete"
                    rec["completed_trip"] = trip
                    rec["completed_at"] = now_ts
                    daftar_complete.append({
                        "at": tid, "driver": rec["driver"], "pkt": rec["pkt"],
                        "trip": trip, "at_time": now_ts,
                    })
                elif (
                    info["assigned"] > 0
                    and info["processed"] == 0
                    and not rec.get("assigned_at")
                    and rec.get("stage") != "Complete"
                ):
                    rec["stage"] = "Assigned"
                    rec["assigned_trip"] = trip
                    rec["assigned_at"] = now_ts
                    daftar_assigned.append({
                        "at": tid, "driver": rec["driver"], "pkt": rec["pkt"],
                        "trip": trip, "at_time": now_ts,
                    })

        rb, db, ra, da, rc, dc = {}, {}, {}, {}, {}, {}
        ra_trip, da_trip, rc_trip, dc_trip = {}, {}, {}, {}
        for rec in registry.values():
            by_trip, asg_map, comp_map, asg_t, comp_t = (
                (db, da, dc, da_trip, dc_trip) if rec["wheel"] == "driver" else (rb, ra, rc, ra_trip, rc_trip)
            )
            n = rec["driver"]
            stage = rec.get("stage") or ("Assigned" if rec.get("assigned_trip") else "Processed")
            if stage == "Complete":
                comp_map[n] = comp_map.get(n, 0) + rec["pkt"]
                t_lbl = rec.get("completed_trip") or rec.get("trip") or "Trip 1"
                comp_t.setdefault(n, {})
                comp_t[n][t_lbl] = comp_t[n].get(t_lbl, 0) + rec["pkt"]
            elif stage == "Assigned":
                asg_map[n] = asg_map.get(n, 0) + rec["pkt"]
                t_lbl = rec.get("assigned_trip") or rec.get("trip") or "Trip 1"
                asg_t.setdefault(n, {})
                asg_t[n][t_lbl] = asg_t[n].get(t_lbl, 0) + rec["pkt"]
            else:
                by_trip.setdefault(n, {})
                by_trip[n][rec["trip"]] = by_trip[n].get(rec["trip"], 0) + rec["pkt"]

        def processed_per_kurir(by_trip):
            return {n: sum(t_map.values()) for n, t_map in by_trip.items() if sum(t_map.values()) > 0}

        day["riders_by_trip"], day["drivers_by_trip"] = rb, db
        day["riders_assigned"], day["drivers_assigned"] = ra, da
        day["riders_complete"], day["drivers_complete"] = rc, dc
        day["riders_assigned_by_trip"], day["drivers_assigned_by_trip"] = ra_trip, da_trip
        day["riders_complete_by_trip"], day["drivers_complete_by_trip"] = rc_trip, dc_trip
        day["riders"] = processed_per_kurir(rb)
        day["drivers"] = processed_per_kurir(db)
        day["last_event"] = {
            "trip": trip,
            "at_time": now_ts,
            "baru": daftar_baru,
            "assigned": daftar_assigned,
            "complete": daftar_complete,
        }
        day["last_file_sig"] = file_sig

        with open(STATS_FILE, "w") as f:
            json.dump(data, f, indent=4)

        log(
            f"✅ {trip}: {len(daftar_baru)} tugas Processed baru | "
            f"{len(daftar_assigned)} tugas berubah jadi Assigned | "
            f"{len(daftar_complete)} tugas Complete."
        )
        per_kurir = defaultdict(list)
        for x in daftar_assigned:
            per_kurir[x["driver"]].append(f"{x['at']} ({x['pkt']} pkt)")
        for kurir, at_list in per_kurir.items():
            log(f"  🔁 {kurir}: {len(at_list)} tugas sudah di-scan -> {', '.join(at_list)}")
        return True

    except Exception as e:
        log(f"❌ Gagal memproses file CSV: {str(e)}")
        return False


# ==========================================================
# BAGIAN 1C — "OTAK" (PENJELAS BERBASIS MODEL BAHASA)
# Semua angka dihitung Python. Model hanya menjelaskan.
# ==========================================================

def get_llm_settings():
    """Mengembalikan (api_key, base_url, model). Environment variable diutamakan."""
    try:
        master = load_master_data()
    except Exception:
        master = {}
    key = (
        os.environ.get("LLM_API_KEY", "").strip()
        or os.environ.get("NVIDIA_API_KEY", "").strip()
        or str(master.get("LLM_API_KEY", "")).strip()
    )
    base = str(master.get("LLM_BASE_URL", "") or LLM_BASE_URL).strip().rstrip("/")
    model = str(master.get("LLM_MODEL", "") or LLM_MODEL).strip()
    return key, base, model


def _extract_time_filters(question):
    q = question or ""
    dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", q)
    times = re.findall(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", q)
    hhmm_list = [f"{int(h):02d}:{m}" for h, m in times]
    time_range = (hhmm_list[0], hhmm_list[1]) if len(hhmm_list) >= 2 else (
        (hhmm_list[0], None) if len(hhmm_list) == 1 else (None, None)
    )
    return dates, time_range


def _match_courier_in_question(question, courier_names):
    q_up = normalize_name(question or "")
    if not q_up or not courier_names:
        return None
    for name in courier_names:
        if name and name in q_up:
            return name
    best = process.extractOne(q_up, courier_names, scorer=fuzz.partial_ratio)
    if best and best[1] >= 80:
        return best[0]
    return None


def build_brain_context(question=""):
    """Menyusun konteks & penjumlahan deterministik di Python sebelum dikirim ke LLM."""
    all_stats = read_all_stats()
    today = get_today_date()
    dates, (t_start, t_end) = _extract_time_filters(question)
    target_dates = dates if dates else ([today] if today in all_stats else sorted(all_stats.keys())[-1:])

    if not target_dates:
        return None

    registry = {}
    trip_total = 0
    last_event = None
    for d_key in target_dates:
        day_obj = all_stats.get(d_key, {})
        trip_total += day_obj.get("trip_count", 0)
        if day_obj.get("last_event"):
            last_event = day_obj["last_event"]
        for tid, rec in day_obj.get("at_registry", {}).items():
            registry[f"{d_key}:{tid}"] = {**rec, "task_id": tid, "date": d_key}

    if not registry:
        return None

    proc_items, asg_items, comp_items = [], [], []
    per_courier = defaultdict(lambda: {
        "wheel": "rider",
        "proc_at": 0, "proc_pkt": 0, "proc_list": [],
        "asg_at": 0, "asg_pkt": 0, "asg_list": [],
        "comp_at": 0, "comp_pkt": 0, "comp_list": [],
    })

    for item in registry.values():
        tid = item["task_id"]
        drv = item["driver"]
        pkt = int(item.get("pkt", 0))
        stage = item.get("stage") or ("Assigned" if item.get("assigned_trip") else "Processed")
        c_info = per_courier[drv]
        c_info["wheel"] = item.get("wheel", "rider")

        if stage == "Complete":
            ts = item.get("completed_at") or "-"
            comp_items.append((tid, drv, pkt, ts))
            c_info["comp_at"] += 1
            c_info["comp_pkt"] += pkt
            c_info["comp_list"].append(f"{tid} ({pkt} pkt, complete {ts})")
        elif stage == "Assigned":
            ts = item.get("assigned_at") or item.get("assigned_trip") or "-"
            asg_items.append((tid, drv, pkt, ts))
            c_info["asg_at"] += 1
            c_info["asg_pkt"] += pkt
            c_info["asg_list"].append(f"{tid} ({pkt} pkt, assigned {ts})")
        else:
            ts = item.get("processed_at") or item.get("trip") or "-"
            proc_items.append((tid, drv, pkt, ts))
            c_info["proc_at"] += 1
            c_info["proc_pkt"] += pkt
            c_info["proc_list"].append(f"{tid} ({pkt} pkt, {ts})")

    sum_proc_at, sum_proc_pkt = len(proc_items), sum(x[2] for x in proc_items)
    sum_asg_at, sum_asg_pkt = len(asg_items), sum(x[2] for x in asg_items)
    sum_comp_at, sum_comp_pkt = len(comp_items), sum(x[2] for x in comp_items)

    lines = [
        f"Tanggal data: {', '.join(target_dates)}",
        f"Total trip tercatat: {trip_total}",
        "",
        "RINGKASAN & PENJUMLAHAN TAHAP TUGAS (DIHITUNG PYTHON):",
        f"- Tahap Processed (belum di-scan): {sum_proc_at} tugas | Total {sum_proc_pkt} paket",
        f"- Tahap Assigned (sudah di-scan): {sum_asg_at} tugas | Total {sum_asg_pkt} paket",
        f"- Tahap Complete (selesai): {sum_comp_at} tugas | Total {sum_comp_pkt} paket",
        f"- Gabungan Processed + Assigned: {sum_proc_at + sum_asg_at} tugas | Total {sum_proc_pkt + sum_asg_pkt} paket",
        f"- Gabungan Semua Tahap: {len(registry)} tugas | Total {sum_proc_pkt + sum_asg_pkt + sum_comp_pkt} paket",
    ]

    if t_start or dates:
        filtered_comp = []
        for tid, drv, pkt, ts in comp_items:
            ts_parts = ts.split(" ")
            ts_date = ts_parts[0] if len(ts_parts) >= 1 else ""
            ts_hhmm = ts_parts[1][:5] if len(ts_parts) >= 2 and len(ts_parts[1]) >= 5 else ""
            if dates and ts_date not in dates:
                continue
            if t_start and t_end and ts_hhmm:
                if not (t_start <= ts_hhmm <= t_end):
                    continue
            elif t_start and ts_hhmm:
                if ts_hhmm < t_start:
                    continue
            filtered_comp.append((tid, drv, pkt, ts))

        f_pkt = sum(x[2] for x in filtered_comp)
        rentang_label = f"{t_start or 'awal'} s/d {t_end or 'akhir'}" if t_start else "semua jam"
        lines += [
            "",
            f"FILTER COMPLETE (Tanggal: {', '.join(target_dates)} | Jam: {rentang_label}):",
            f"- Jumlah tugas Complete sesuai filter: {len(filtered_comp)} tugas | Total {f_pkt} paket",
        ]
        for tid, drv, pkt, ts in filtered_comp[:50]:
            lines.append(f"  * Task ID: {tid} | Isi: {pkt} paket | Kurir: {drv} | Waktu Complete: {ts}")

    if asg_items:
        lines += ["", f"RINCIAN TUGAS TAHAP ASSIGNED ({sum_asg_at} tugas, {sum_asg_pkt} paket):"]
        for tid, drv, pkt, ts in asg_items[:60]:
            lines.append(f"  * Task ID: {tid} | Isi: {pkt} paket | Kurir: {drv} | Waktu/Trip: {ts}")

    if comp_items:
        lines += ["", f"RINCIAN TUGAS TAHAP COMPLETE ({sum_comp_at} tugas, {sum_comp_pkt} paket):"]
        for tid, drv, pkt, ts in comp_items[:60]:
            lines.append(f"  * Task ID: {tid} | Isi: {pkt} paket | Kurir: {drv} | Waktu Complete: {ts}")

    matched_driver = _match_courier_in_question(question, list(per_courier.keys()))
    if matched_driver:
        c = per_courier[matched_driver]
        tot_at_c = c["proc_at"] + c["asg_at"] + c["comp_at"]
        tot_pkt_c = c["proc_pkt"] + c["asg_pkt"] + c["comp_pkt"]
        pa_pkt_c = c["proc_pkt"] + c["asg_pkt"]
        lines += [
            "",
            f"REKAP KHUSUS KURIR: {matched_driver} ({c['wheel'].upper()}):",
            f"- Processed: {c['proc_at']} tugas / {c['proc_pkt']} paket -> {', '.join(c['proc_list']) if c['proc_list'] else '-'}",
            f"- Assigned: {c['asg_at']} tugas / {c['asg_pkt']} paket -> {', '.join(c['asg_list']) if c['asg_list'] else '-'}",
            f"- Complete: {c['comp_at']} tugas / {c['comp_pkt']} paket -> {', '.join(c['comp_list']) if c['comp_list'] else '-'}",
            f"- Penjumlahan Processed + Assigned: {c['proc_at'] + c['asg_at']} tugas / {pa_pkt_c} paket",
            f"- Total Keseluruhan Kurir: {tot_at_c} tugas / {tot_pkt_c} paket",
        ]
    else:
        lines += ["", "REKAP PER KURIR (ANGKA DIHITUNG PYTHON):"]
        for name, c in sorted(per_courier.items()):
            tot_pkt_c = c["proc_pkt"] + c["asg_pkt"] + c["comp_pkt"]
            lines.append(
                f"- {name}: Processed={c['proc_at']} tugas ({c['proc_pkt']} pkt), "
                f"Assigned={c['asg_at']} tugas ({c['asg_pkt']} pkt), "
                f"Complete={c['comp_at']} tugas ({c['comp_pkt']} pkt) | Total={tot_pkt_c} pkt"
            )

    if last_event:
        lines += [
            "",
            f"KEJADIAN MUAT CSV TERAKHIR ({last_event.get('trip')} | {last_event.get('at_time', '-')}):",
            f"- Baru Processed: {len(last_event.get('baru', []))} tugas",
            f"- Baru Assigned: {len(last_event.get('assigned', []))} tugas",
            f"- Baru Complete: {len(last_event.get('complete', []))} tugas",
        ]

    dr = all_stats.get(today, {}).get("drivers", {})
    if len(dr) >= 2:
        lines += [
            "",
            "TOTAL PAKET PER DRIVER: " + ", ".join(f"{k}={v}" for k, v in sorted(dr.items())),
            f"Selisih terbesar antar driver: {max(dr.values()) - min(dr.values())} paket",
        ]
    return "\n".join(lines)


def ask_llm(question):
    key, base_url, model = get_llm_settings()
    if not key:
        return "❌ API key LLM belum diisi (atur env LLM_API_KEY/NVIDIA_API_KEY atau master_courier.json)."
    question = (question or "").strip() or (
        "Jelaskan kondisi terakhir: tugas apa saja yang baru Processed, sudah berubah jadi Assigned, "
        "dan sudah Complete beserta jumlah paket, kurir, serta penjumlahannya."
    )
    context = build_brain_context(question)
    if not context:
        return "❌ Belum ada data. Muat CSV dulu."

    system = (
        "Kamu asisten operasional hub logistik. Jawab dalam Bahasa Indonesia yang sederhana dan singkat. "
        "ATURAN KERAS: (1) Pakai HANYA data yang diberikan. (2) JANGAN menghitung atau menebak angka sendiri; "
        "kutip angka, Task ID, nama kurir, jumlah paket, dan waktu persis seperti di data. "
        "(3) Kalau datanya tidak ada, bilang 'datanya tidak ada'. "
        "(4) Processed = belum di-scan; Assigned = sudah di-scan; Complete = sudah selesai."
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": f"DATA:\n{context}\n\nPERTANYAAN:\n{question}"},
        ],
        "temperature": 0.2,
        "max_tokens": 2000,
    }
    try:
        r = requests.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=120,
        )
        if r.status_code != 200:
            return f"❌ API membalas {r.status_code}: {r.text[:200]}"
        msg = r.json()["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        return text if text else "❌ Model tidak memberi jawaban (coba lagi)."
    except Exception as e:
        return f"❌ Gagal menghubungi model: {e}"


# ==========================================================
# BAGIAN 2 — JEMBATAN PYTHON <-> TAMPILAN WEB
# ==========================================================

class Api:
    def __init__(self):
        self._lock = threading.Lock()
        self._logs = []
        self._seq = 0
        self._loaded_csv = None
        self._driver_tasks = {}
        self._file_label = "Belum ada file dipilih..."
        self._is_sending = False
        self._brain_busy = False
        self._status_filter = empty_status_filter()
        self._log("Sistem Siap. Silakan klik tombol 'Ambil CSV Terbaru (Otomatis)'.")

    def _log(self, text):
        with self._lock:
            self._seq += 1
            self._logs.append((self._seq, datetime.now().strftime("%H:%M:%S"), text))
            if len(self._logs) > 500:
                self._logs = self._logs[-500:]

    def get_logs(self, since):
        with self._lock:
            new = [{"seq": s, "ts": t, "text": x} for (s, t, x) in self._logs if s > since]
            return {"logs": new, "sending": self._is_sending}

    def get_state(self):
        day = read_all_stats().get(get_today_date(), {})
        riders = day.get("riders", {})
        drivers = day.get("drivers", {})
        last_ev = day.get("last_event") or {}
        return {
            "trip_count": day.get("trip_count", 0),
            "last_update": last_ev.get("at_time", ""),
            "riders": riders,
            "drivers": drivers,
            "riders_by_trip": day.get("riders_by_trip", {}),
            "drivers_by_trip": day.get("drivers_by_trip", {}),
            "riders_assigned": day.get("riders_assigned", {}),
            "drivers_assigned": day.get("drivers_assigned", {}),
            "riders_complete": day.get("riders_complete", {}),
            "drivers_complete": day.get("drivers_complete", {}),
            "riders_assigned_by_trip": day.get("riders_assigned_by_trip", {}),
            "drivers_assigned_by_trip": day.get("drivers_assigned_by_trip", {}),
            "riders_complete_by_trip": day.get("riders_complete_by_trip", {}),
            "drivers_complete_by_trip": day.get("drivers_complete_by_trip", {}),
            "couriers": sorted(list(riders.keys()) + list(drivers.keys())),
            "file": self._file_label,
            "status_filter": self._status_filter,
        }

    def _load_csv(self, filename):
        self._file_label = os.path.basename(filename)
        self._log(f"File terpilih: {os.path.basename(filename)}")
        try:
            self._driver_tasks = dict(process_dispatch_csv(filename))
            self._status_filter = extract_status_breakdown(filename)
        except Exception as e:
            self._driver_tasks = {}
            self._loaded_csv = None
            self._status_filter = empty_status_filter()
            self._log(f"❌ Gagal membaca file CSV: {str(e)}")
            return
        self._loaded_csv = filename
        update_stats_from_csv(filename, self._log)

    def load_latest_csv(self):
        filename = get_latest_csv_file()
        if filename:
            self._load_csv(filename)
        else:
            self._log("❌ Tidak ada file assignment_task_*.csv di folder Downloads mana pun!")
        return self.get_state()

    def browse_file(self):
        try:
            dialog_type = webview.FileDialog.OPEN
        except AttributeError:
            dialog_type = webview.OPEN_DIALOG
        result = webview.windows[0].create_file_dialog(dialog_type, file_types=("CSV Files (*.csv)",))
        if result:
            self._load_csv(result[0])
        return self.get_state()

    def reset_daily(self):
        if os.path.exists(STATS_FILE):
            os.remove(STATS_FILE)
        self._log("🔄 Data akumulasi harian berhasil direset.")
        return self.get_state()

    def execute(self, mode, selected, dry_run, confirmed=False):
        if self._is_sending:
            return {"status": "busy"}

        if not self._driver_tasks:
            return {"status": "warn", "message": "Muat file CSV dulu sebelum mengirim."}

        mode = str(mode)
        selected = list(selected or [])

        if mode == "3":
            if not selected:
                return {"status": "warn",
                        "message": "Pilih setidaknya satu kurir pada daftar ceklis untuk Mode Kurir Spesifik!"}
            tidak_ada = [n for n in selected if n not in self._driver_tasks]
            if tidak_ada and confirmed is False:
                self._log(f"⚠️ Tidak ada tugas 'Processed' di file ini untuk: {tidak_ada}")

        try:
            master = load_master_data()
        except Exception as e:
            self._log(f"❌ Gagal membaca master_courier.json di folder aplikasi: {e}")
            return {"status": "error"}

        tasks_to_send = select_tasks(mode, self._driver_tasks, master, selected)
        if not tasks_to_send:
            self._log("⚠️ Tidak ada data kurir yang cocok dengan pilihan tersebut.")
            return {"status": "error"}

        total_tasks = sum(len(t) for t in tasks_to_send.values())

        if not dry_run and not confirmed:
            mtime = time.strftime("%d-%m-%Y %H:%M", time.localtime(os.path.getmtime(self._loaded_csv)))
            return {
                "status": "need_confirm",
                "message": (f"File: {os.path.basename(self._loaded_csv)} (diubah {mtime})\n"
                           f"{len(tasks_to_send)} kurir, {total_tasks} tugas akan dikirim ke webhook.\n\nLanjut kirim?"),
            }

        self._log(f"🚀 Mode {mode} | {len(tasks_to_send)} kurir, {total_tasks} tugas (Dry Run: {dry_run})")
        self._is_sending = True
        threading.Thread(
            target=self._send_worker, args=(tasks_to_send, master, bool(dry_run)), daemon=True
        ).start()
        return {"status": "started"}

    def ask_brain(self, question=""):
        if self._brain_busy:
            return {"status": "busy"}
        self._brain_busy = True
        threading.Thread(target=self._brain_worker, args=(str(question or ""),), daemon=True).start()
        return {"status": "started"}

    def _brain_worker(self, question):
        try:
            self._log("🧠 Otak sedang berpikir...")
            jawaban = ask_llm(question)
            self._log(jawaban if jawaban.startswith("❌") else "🧠 " + jawaban)
        finally:
            self._brain_busy = False

    def cancel_notice(self):
        self._log("❎ Dibatalkan, tidak ada yang dikirim.")
        return True

    def _send_worker(self, tasks_to_send, master, dry_run):
        try:
            send_live_report(tasks_to_send, master, dry_run, self._log)
        except Exception as e:
            self._log(f"❌ Error saat mengirim: {e}")
        finally:
            self._is_sending = False


# ==========================================================
# BAGIAN 3 — TAMPILAN (HTML + CSS + JavaScript — CLEAR GLASS ORANGE)
# ==========================================================

HTML = r"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8">
<title>Dispatch &amp; AI Operations Assistant</title>
<style>
:root{
  --orange:#ff6a00; --orange-soft:#ff9447;
  --text:#ffffff; --muted:#f3e5d8; --dim:#cbb7a6;
  --glass-border:rgba(255,240,225,.46);
  --glass-blur:2px;
  --glass-sat:180%;
  --glass-fill:linear-gradient(135deg,rgba(255,255,255,.07) 0%,rgba(255,255,255,.008) 45%,rgba(255,255,255,.035) 100%);
  --glass-rim:inset 0 1px 0 rgba(255,255,255,.65),inset 1px 0 0 rgba(255,255,255,.28),inset 0 -1px 0 rgba(255,255,255,.14),inset -1px 0 0 rgba(255,255,255,.10),inset 0 0 26px rgba(255,255,255,.04);
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{
  font-family:'Inter','Segoe UI',system-ui,-apple-system,sans-serif;
  color:var(--text); background:#080402; overflow:hidden; font-size:13px;
}

.bg{position:fixed;inset:0;z-index:-4;background:#080402}
.bg-dim{
  position:fixed;inset:0;z-index:-3;
  background:
    radial-gradient(circle at 75% 20%, rgba(255,120,20,.26), transparent 45%),
    linear-gradient(145deg, #070302 0%, #140803 60%, #080402 100%);
}
.blob{
  position:fixed;border-radius:50%;z-index:-2;
  opacity:.88;will-change:transform;
  box-shadow:
    inset -14px -14px 28px rgba(90,24,4,.75),
    inset 12px 12px 24px rgba(255,225,175,.55);
}
.b1{
  width:360px;height:360px;right:7%;top:6%;
  background:radial-gradient(circle at 30% 30%, #ffe0ad 0%, #ff7b1c 48%, #9a3412 100%);
  animation:drift1 18s ease-in-out infinite alternate;
}
.b2{
  width:300px;height:300px;left:12%;bottom:8%;
  background:radial-gradient(circle at 32% 32%, #ffc980 0%, #ea580c 55%, #5c1803 100%);
  animation:drift2 20s ease-in-out infinite alternate;
}
.b3{
  width:220px;height:220px;left:45%;top:20%;
  background:radial-gradient(circle at 30% 30%, #ffebb8 0%, #f97316 58%, #7c2d12 100%);
  opacity:.75;
  animation:drift1 24s ease-in-out infinite alternate-reverse;
}
.shine{
  position:fixed;top:0;bottom:0;width:28vw;z-index:-1;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,205,145,.12),transparent);
  animation:sweep 10s ease-in-out infinite alternate;will-change:transform;
}

@keyframes drift1{0%{transform:translate3d(0,0,0)}100%{transform:translate3d(-14vw,10vh,0)}}
@keyframes drift2{0%{transform:translate3d(0,0,0)}100%{transform:translate3d(12vw,-9vh,0)}}
@keyframes sweep{from{transform:translate3d(-35vw,0,0) skewX(-10deg)}to{transform:translate3d(115vw,0,0) skewX(-10deg)}}
@keyframes cardEnter{
  from{opacity:0;transform:translateY(6px)}
  to{opacity:1;transform:translateY(0)}
}
@keyframes alertPulse{
  0%,100%{box-shadow:inset 0 1px 1px rgba(255,255,255,.45),0 14px 32px rgba(0,0,0,.38),0 0 0 0 rgba(248,113,113,.38)}
  50%{box-shadow:inset 0 1px 1px rgba(255,255,255,.45),0 14px 32px rgba(0,0,0,.38),0 0 18px 2px rgba(248,113,113,.24)}
}
@keyframes barGrow{
  from{transform:scaleX(0);transform-origin:left center}
  to{transform:scaleX(1);transform-origin:left center}
}
@keyframes barShimmer{
  0%,68%{transform:translate3d(-140%,0,0) skewX(-20deg)}
  100%{transform:translate3d(260%,0,0) skewX(-20deg)}
}
@keyframes btnShimmer{
  0%,62%{transform:translate3d(-130%,0,0) skewX(-22deg)}
  100%{transform:translate3d(240%,0,0) skewX(-22deg)}
}
@keyframes conveyorRoll{
  from{background-position:0 0,0 0}
  to{background-position:56px 0,56px 0}
}
@keyframes parcelRun{
  0%{transform:translate3d(-44px,0,0) scale(.96);opacity:0}
  8%{opacity:1}
  50%{transform:translate3d(calc(var(--cw, 620px) * 0.5),-2px,0) scale(1.03);opacity:1}
  92%{opacity:1}
  100%{transform:translate3d(calc(var(--cw, 620px) + 28px),0,0) scale(.96);opacity:0}
}
@keyframes shockwaveRing{
  0%{transform:translate(-50%,-50%) scale(.25);opacity:.9}
  100%{transform:translate(-50%,-50%) scale(2.5);opacity:0}
}
@keyframes buttonRecoil{
  0%{transform:scale(1)}
  30%{transform:scale(.95) translateY(1px)}
  70%{transform:scale(1.02) translateY(-1px)}
  100%{transform:scale(1) translateY(0)}
}
@keyframes chartSwitch{
  from{opacity:.25;transform:translateY(4px)}
  to{opacity:1;transform:translateY(0)}
}
@keyframes logSlide{
  from{opacity:0;transform:translateX(-6px)}
  to{opacity:1;transform:translateX(0)}
}
@keyframes runGlow{
  0%,100%{box-shadow:0 6px 18px rgba(234,88,12,.38)}
  50%{box-shadow:0 8px 24px rgba(255,122,31,.62)}
}
@keyframes liveGlow{
  0%,100%{box-shadow:0 6px 20px rgba(220,38,38,.40)}
  50%{box-shadow:0 8px 26px rgba(239,68,68,.70)}
}
@keyframes skel{50%{opacity:.35}}

body.noanim .bg,body.noanim .blob,body.noanim .shine,
body.noanim .glass,body.noanim .stat,body.noanim .run,
body.noanim .bar,body.noanim .bar::after,body.noanim .run::after,
body.noanim .conveyor-belt,body.noanim .conveyor-parcel,
body.noanim .shockwave,body.noanim .recoil,
body.noanim .chartscroll,body.noanim .log-line,
body.noanim .tab-ind,body.noanim .toast,body.noanim .skeleton{animation:none !important;transition:none !important}
body.noanim .glass,body.noanim .stat,body.noanim .toast{
  backdrop-filter:none !important;-webkit-backdrop-filter:none !important;
}
body.noanim .glass{background:rgba(16,10,7,.78);box-shadow:0 12px 26px rgba(0,0,0,.45)}
body.noanim .stat{background:rgba(16,10,7,.78)}
body.noanim .glass::before{display:none}

.glass{
  position:relative;
  background:var(--glass-fill);
  backdrop-filter:blur(var(--glass-blur)) saturate(var(--glass-sat));
  -webkit-backdrop-filter:blur(var(--glass-blur)) saturate(var(--glass-sat));
  border:1px solid var(--glass-border);
  border-radius:22px;
  box-shadow:
    var(--glass-rim),
    0 14px 30px rgba(0,0,0,.30);
  animation:cardEnter .38s ease-out both;
}
.glass::before{
  content:"";position:absolute;inset:0;border-radius:inherit;pointer-events:none;
  background:radial-gradient(circle at var(--mx,30%) var(--my,0%),rgba(255,248,238,.20),transparent 48%);
}

.app{display:grid;grid-template-rows:1fr auto;gap:10px;height:100vh;padding:12px 18px}
.main{display:grid;grid-template-columns:300px minmax(0,1fr) 340px;gap:12px;min-height:0}
.col{min-height:0;display:flex;flex-direction:column;gap:10px}

.left{padding:14px;overflow-y:auto;animation-delay:.04s}
.sec-title{font-weight:800;font-size:12.5px;margin:0 0 8px;display:flex;align-items:center;gap:6px;color:#ffffff;text-shadow:0 1px 5px rgba(0,0,0,.75)}
.filebox{background:rgba(10,6,3,.14);border:1px solid rgba(255,225,195,.22);border-radius:12px;padding:8px 10px;font-family:Consolas,monospace;font-size:11px;color:#fff8f0;text-shadow:0 1px 4px rgba(0,0,0,.75);margin-bottom:8px;word-break:break-all}
.btn{
  position:relative;overflow:hidden;display:block;width:100%;
  border:1px solid var(--glass-border);background:rgba(255,255,255,.08);color:var(--text);
  font:inherit;font-weight:700;font-size:11.5px;padding:9px;border-radius:12px;cursor:pointer;margin-bottom:7px;letter-spacing:.3px;
  text-shadow:0 1px 4px rgba(0,0,0,.65);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.32);
  transition:transform .14s ease,background .14s ease,border-color .14s ease;
}
.btn:hover{background:rgba(255,155,75,.20);border-color:rgba(255,200,145,.7);transform:translateY(-1px)}
.btn:active{transform:translateY(0) scale(.98)}
.btn.primary{background:linear-gradient(135deg,#ff7b1c,#ea580c);border-color:rgba(255,225,190,.42);color:#fff;box-shadow:inset 0 1px 0 rgba(255,255,255,.45),0 6px 16px rgba(234,88,12,.35)}
.btn.primary:hover{filter:brightness(1.08)}
.btn.danger{color:#fed7aa;font-size:11px}

.recoil{animation:buttonRecoil .36s ease-out !important}
.shockwave{
  position:absolute;left:50%;top:50%;width:38px;height:38px;border-radius:50%;pointer-events:none;
  border:2px solid rgba(255,225,170,.9);background:rgba(255,155,75,.24);
  animation:shockwaveRing .45s ease-out forwards;
}

.hr{height:1px;background:rgba(255,225,195,.22);margin:10px 0}
.radio{display:flex;align-items:center;gap:9px;padding:5px 4px;border-radius:8px;cursor:pointer;font-weight:600;font-size:12.5px;color:#fff8f0;text-shadow:0 1px 5px rgba(0,0,0,.75);transition:background .14s ease}
.radio:hover{background:rgba(255,255,255,.10)}
.radio input,.check input{accent-color:var(--orange);width:17px;height:17px;margin:0;cursor:pointer}

.sub-row{display:flex;align-items:center;justify-content:space-between;gap:6px;margin:9px 0 5px}
.sub{font-size:11px;color:#fff8f0;font-weight:700;letter-spacing:.4px;text-shadow:0 1px 4px rgba(0,0,0,.75)}
.sel-actions{display:flex;align-items:center;gap:6px;font-size:10.5px;font-family:Consolas,monospace}
.sel-pill{color:#fed7aa;font-weight:700;text-shadow:0 1px 4px rgba(0,0,0,.75)}
.mini-btn{
  border:1px solid rgba(255,205,155,.32);background:rgba(255,255,255,.08);color:#fffaf5;
  border-radius:7px;padding:2px 6px;font-family:Consolas,monospace;font-size:10px;font-weight:700;cursor:pointer;
  text-shadow:0 1px 3px rgba(0,0,0,.7);
}
.mini-btn:hover{background:rgba(249,115,22,.28);border-color:rgba(255,205,155,.7)}

.searchbox{
  width:100%;background:rgba(10,6,3,.14);border:1px solid var(--glass-border);
  border-radius:11px;padding:7px 9px;color:var(--text);font-family:Consolas,monospace;
  font-size:11.5px;margin-bottom:6px;outline:none;transition:border-color .2s ease,box-shadow .2s ease;
}
.searchbox::placeholder{color:#e7d5c5}
.searchbox:focus{border-color:rgba(255,185,120,.85);background:rgba(12,7,4,.30);box-shadow:0 0 0 3px rgba(249,115,22,.18)}

.courier-list{background:rgba(10,6,3,.12);border-radius:12px;border:1px solid var(--glass-border);max-height:190px;overflow-y:auto;padding:4px 8px}
.check{display:flex;align-items:center;gap:9px;padding:4.5px 4px;border-radius:7px;cursor:pointer;font-family:Consolas,monospace;font-size:11.5px;color:#fff8f0;text-shadow:0 1px 4px rgba(0,0,0,.75)}
.check:hover{background:rgba(255,255,255,.10)}
.empty,.noData{color:#fff8f0;font-family:Consolas,monospace;font-size:11.5px;padding:10px 4px;text-shadow:0 1px 5px rgba(0,0,0,.85)}
.noData{text-align:center;padding:50px 0}
.dry{margin-top:10px;color:#fed7aa;font-weight:700;font-size:12px;text-shadow:0 1px 5px rgba(0,0,0,.8)}

.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.stat{
  border-radius:16px;padding:8px 12px;
  border:1px solid var(--glass-border);
  background:var(--glass-fill);
  backdrop-filter:blur(var(--glass-blur)) saturate(var(--glass-sat));
  -webkit-backdrop-filter:blur(var(--glass-blur)) saturate(var(--glass-sat));
  box-shadow:var(--glass-rim),0 8px 20px rgba(0,0,0,.26);
  animation:cardEnter .38s ease-out both;
  transition:transform .16s ease,border-color .16s ease;
}
.stat:hover{transform:translateY(-2px);border-color:rgba(255,205,155,.7)}
.stat:nth-child(1){animation-delay:.06s}
.stat:nth-child(2){animation-delay:.10s}
.stat:nth-child(3){animation-delay:.14s}
.stat:nth-child(4){animation-delay:.18s}
.stat .l{font-size:10.5px;font-weight:800;color:#fed7aa;letter-spacing:.4px;text-shadow:0 1px 5px rgba(0,0,0,.8)}
.stat .v{font-size:24px;font-weight:800;margin-top:2px;line-height:1.1;color:#ffffff;text-shadow:0 1px 8px rgba(0,0,0,.85);transition:transform .2s ease,color .2s ease}

.chartpanel{flex:1;min-height:0;display:flex;flex-direction:column;padding:12px 14px;animation-delay:.10s}
.chart-top{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:0 0 6px;flex-wrap:wrap}
.chart-title-wrap{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.chartpanel h2{margin:0;font-size:14.5px;letter-spacing:.5px;color:#ffffff;text-shadow:0 1px 6px rgba(0,0,0,.8)}
.chart-ts{font-family:Consolas,monospace;font-size:10.5px;font-weight:700;color:#fed7aa;background:rgba(10,6,3,.22);border:1px solid rgba(255,200,145,.36);border-radius:8px;padding:2px 7px;text-shadow:0 1px 4px rgba(0,0,0,.75)}

.status-filter-bar{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.status-label{font-size:10.5px;font-weight:800;color:#fed7aa;letter-spacing:.3px;text-shadow:0 1px 4px rgba(0,0,0,.75)}
.status-select{
  background:rgba(10,6,3,.26);color:#ffffff;border:1px solid rgba(255,200,145,.42);
  border-radius:9px;padding:4px 8px;font-family:Consolas,monospace;font-size:11px;font-weight:700;
  outline:none;cursor:pointer;transition:border-color .2s ease,box-shadow .2s ease,color .2s ease;
}
.status-select:focus{border-color:rgba(255,200,145,.85)}

.conveyor-wrap{
  position:relative;height:36px;border-radius:14px;margin:0 0 8px;
  background:rgba(10,6,3,.18);border:1px solid rgba(255,200,145,.30);
  overflow:hidden;display:flex;align-items:center;
}
.conveyor-belt{
  position:absolute;inset:0;
  background-image:
    repeating-linear-gradient(90deg,rgba(255,175,105,.22) 0 12px,transparent 12px 28px),
    repeating-linear-gradient(90deg,transparent 0 14px,rgba(255,130,45,.45) 14px 22px,transparent 22px 28px);
  background-size:28px 100%,28px 100%;
  animation:conveyorRoll 1.2s linear infinite;
}
.conveyor-track-line{
  position:absolute;left:0;right:0;bottom:2px;height:2px;
  background:linear-gradient(90deg,transparent,rgba(255,185,115,.72),transparent);
}
.conveyor-parcel{
  position:absolute;left:0;top:50%;margin-top:-13px;z-index:1;
  font-size:25px;line-height:1;user-select:none;pointer-events:none;
  animation:parcelRun 4.6s linear var(--pd, 0s) infinite;will-change:transform;
}
.turbo .conveyor-belt{animation-duration:.35s !important}
.turbo .conveyor-parcel{animation-duration:1.4s !important}

.tabs{position:relative;display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-bottom:10px}
.tab{
  padding:7px;border-radius:11px;text-align:center;font-weight:800;font-size:12px;cursor:pointer;
  border:1px solid var(--glass-border);background:rgba(255,255,255,.06);color:#fff8f0;
  text-shadow:0 1px 4px rgba(0,0,0,.75);
  transition:background .15s ease,color .15s ease,border-color .15s ease;
}
.tab:hover{color:#ffffff}
.tab.on{background:linear-gradient(135deg,rgba(255,122,31,.42),rgba(234,88,12,.22));color:#ffffff;border-color:rgba(255,205,155,.72)}
.tab-ind{
  position:absolute;bottom:-6px;left:0;height:3px;width:calc(50% - 4px);border-radius:3px;
  background:linear-gradient(90deg,#fde047,#ff7b1c);box-shadow:0 0 10px rgba(249,115,22,.75);
  transition:transform .3s cubic-bezier(.34,1.56,.64,1);
}
.tab-ind.r{transform:translateX(calc(100% + 8px))}

.ctitle{text-align:center;font-weight:700;font-size:13px;color:#fff8f0;text-shadow:0 1px 5px rgba(0,0,0,.8);margin:0 0 6px}
.chartscroll{flex:1;min-height:0;display:flex;flex-direction:column;overflow-y:auto;padding-right:6px}
.chartscroll.switching{animation:chartSwitch .22s ease-out both}
.row{display:grid;grid-template-columns:175px 1fr;align-items:center;gap:8px;flex-shrink:0;border-radius:6px;cursor:pointer;transition:background .15s ease}
.row:hover{background:rgba(255,255,255,.10)}
.row.picked{background:rgba(255,155,75,.22);box-shadow:inset 0 0 0 1px rgba(255,205,155,.6)}
.row .n{text-align:right;color:#fff8f0;text-shadow:0 1px 5px rgba(0,0,0,.85);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600}
.track{display:flex;align-items:center;gap:6px}
.bar{
  position:relative;display:flex;border-radius:5px;overflow:hidden;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.35),0 2px 6px rgba(0,0,0,.32);
  animation:barGrow .5s ease-out both;
  transition:width .5s ease;
}
.bar::after{
  content:"";position:absolute;inset:0;width:45%;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.28),transparent);
  animation:barShimmer 5s ease-in-out var(--sd, 0s) infinite;
}
.seg{height:100%;min-width:0}
.tot{font-weight:800;color:#ffffff;text-shadow:0 1px 5px rgba(0,0,0,.85);white-space:nowrap;flex-shrink:0}

.chartscroll.rider-mode{gap:1.5px}
.chartscroll.rider-mode .row{height:18px}
.chartscroll.rider-mode .row .n{font-size:12px}
.chartscroll.rider-mode .bar{height:11px}
.chartscroll.rider-mode .tot{font-size:11.5px}

.chartscroll.driver-mode{gap:10px;justify-content:center}
.chartscroll.driver-mode .row{height:36px}
.chartscroll.driver-mode .row .n{font-size:13.5px;font-weight:700}
.chartscroll.driver-mode .bar{height:20px;border-radius:6px}
.chartscroll.driver-mode .tot{font-size:13.5px}

.legend{display:flex;flex-wrap:wrap;gap:4px 14px;justify-content:center;padding-top:6px;font-size:11px;color:#fff8f0;text-shadow:0 1px 5px rgba(0,0,0,.8)}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px;vertical-align:-1px}

.eq{flex:1;min-height:0;display:flex;flex-direction:column;padding:12px 14px;animation-delay:.08s;transition:border-color .25s}
.eq.alert-pulse{animation:cardEnter .38s ease-out both,alertPulse 2.8s ease-in-out infinite}
.eq h3{
  text-align:center;font-size:17.5px;font-weight:800;
  letter-spacing:.6px;margin:0 0 8px;color:#ffffff;text-shadow:0 1px 6px rgba(0,0,0,.8);
}
.eqbody{flex:1;min-height:0;overflow-y:auto;padding-right:4px;display:flex;flex-direction:column;justify-content:space-between}
.eqstatus{font-weight:800;font-size:11.5px;margin:0 2px 6px;flex-shrink:0;text-shadow:0 1px 5px rgba(0,0,0,.85)}
.eqgroups{display:flex;flex-direction:column;gap:8px;flex:1;justify-content:stretch}
.grp{
  flex:1;min-height:0;display:flex;flex-direction:column;justify-content:center;
  border:1px solid rgba(255,225,195,.22);border-radius:14px;padding:10px 12px;
  background:rgba(255,255,255,.025);box-shadow:inset 0 1px 0 rgba(255,255,255,.40);
  transition:border-color .15s ease,background .15s ease,transform .15s ease;
}
.grp:hover{border-color:rgba(255,205,155,.68);background:rgba(255,255,255,.10);transform:translateY(-1px)}
.grp .gn{font-weight:800;font-size:13.5px;color:#fed7aa;margin-bottom:5px;text-shadow:0 1px 5px rgba(0,0,0,.8)}
.grp .m{
  font-family:Consolas,monospace;font-size:13.5px;font-weight:700;
  padding:2.5px 0 2.5px 4px;color:#fff8f0;text-shadow:0 1px 5px rgba(0,0,0,.85);
}
.grp .d{
  font-family:Consolas,monospace;font-size:11.5px;color:#f3e5d8;
  margin-top:6px;font-weight:700;line-height:1.4;text-shadow:0 1px 4px rgba(0,0,0,.8);
}

.logbox{height:250px;padding:12px;display:flex;flex-direction:column;animation-delay:.14s}
.loghead{display:flex;justify-content:space-between;align-items:center;gap:4px;margin-bottom:6px;flex-wrap:wrap}
.logtabs{display:flex;align-items:center;gap:4px}
.logtab{
  padding:4px 8px;border-radius:8px;font-weight:800;font-size:10px;cursor:pointer;white-space:nowrap;
  border:1px solid var(--glass-border);background:rgba(255,255,255,.06);color:#fff8f0;
  text-shadow:0 1px 4px rgba(0,0,0,.75);
  transition:background .15s ease,color .15s ease,border-color .15s ease;
}
.logtab:hover{color:#ffffff}
.logtab.on{background:linear-gradient(135deg,rgba(255,122,31,.42),rgba(234,88,12,.22));color:#ffffff;border-color:rgba(255,205,155,.72)}
.logbtns{display:flex;align-items:center;gap:4px}
.loghead .btn{width:auto;margin:0;padding:4px 7px;font-size:10px;border-radius:8px}
.log,.ai-feed{
  flex:1;overflow-y:auto;background:rgba(10,6,3,.16);border:1px solid rgba(255,225,195,.20);
  border-radius:12px;padding:8px 10px;font-family:Consolas,monospace;font-size:12px;line-height:1.5;
  white-space:pre-wrap;word-break:break-word;text-shadow:0 1px 4px rgba(0,0,0,.8);
}
.log-line{display:inline;animation:logSlide .2s ease-out both}
.log .ts{color:#d6c3b3}
.t-success{color:#4ade80}.t-warn{color:#fbbf24}.t-error{color:#f87171}.t-info{color:#fed7aa}.t-default{color:#ffffff}
.ai-pane{flex:1;min-height:0;display:none;flex-direction:column}
.ai-pane.on{display:flex}
.ai-msg-q{color:#fed7aa;font-weight:700;margin-top:6px}
.ai-msg-a{color:#ffffff;margin-bottom:6px}
.askrow{display:flex;gap:6px;margin-top:6px}
.askrow .searchbox{margin:0;flex:1}
.askrow .btn{width:auto;margin:0;padding:6px 12px}

.run{
  position:relative;overflow:hidden;display:block;width:100%;border:1px solid rgba(255,230,200,.42);padding:12px;border-radius:18px;
  font:inherit;font-weight:800;font-size:15px;letter-spacing:.5px;color:#fff;cursor:pointer;
  background:linear-gradient(135deg,#ff7b1c,#ea580c);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.5);
  animation:cardEnter .38s ease-out .16s both,runGlow 3.4s ease-in-out infinite;
  transition:transform .14s ease,filter .14s ease,background .2s ease;
}
.run.live-mode{
  background:linear-gradient(135deg,#ef4444,#b91c1c);
  animation:cardEnter .38s ease-out .16s both,liveGlow 2.6s ease-in-out infinite;
}
.run::after{
  content:"";position:absolute;inset:0;width:36%;pointer-events:none;
  background:linear-gradient(90deg,transparent,rgba(255,255,255,.28),transparent);
  animation:btnShimmer 4.5s ease-in-out infinite;
}
.run:hover{filter:brightness(1.08);transform:translateY(-1px)}
.run:active{transform:translateY(0) scale(.99)}
.run:disabled{filter:grayscale(.6) brightness(.7);cursor:not-allowed;animation:none}
.run:disabled::after{display:none}

.overlay{position:fixed;inset:0;background:rgba(10,6,3,.34);display:none;align-items:center;justify-content:center;z-index:50}
.overlay.show{display:flex;animation:cardEnter .18s ease-out both}
.modal{
  width:440px;padding:22px;
  background:linear-gradient(135deg,rgba(255,255,255,.08),rgba(255,155,75,.04));
  backdrop-filter:blur(4px) saturate(180%) url(#liquid);
  border:1px solid var(--glass-border);
}
.modal h4{margin:0 0 10px;font-size:16px;color:var(--orange-soft);text-shadow:0 1px 4px rgba(0,0,0,.75)}
.modal p{margin:0 0 18px;white-space:pre-line;line-height:1.55;font-size:13px;color:#fff8f0;text-shadow:0 1px 4px rgba(0,0,0,.75)}
.modal .acts{display:flex;gap:10px;justify-content:flex-end}
.modal .btn{width:auto;margin:0;padding:9px 20px}

.skeleton{animation:skel .9s ease-in-out infinite !important}

#toasts{position:fixed;left:50%;bottom:78px;transform:translateX(-50%);z-index:60;display:flex;flex-direction:column;gap:6px;align-items:center;pointer-events:none}
.toast{
  padding:8px 16px;border-radius:16px;font-size:12.5px;font-weight:700;color:#ffffff;max-width:520px;
  background:linear-gradient(135deg,rgba(255,255,255,.09),rgba(255,155,75,.04));
  backdrop-filter:blur(4px) saturate(180%);-webkit-backdrop-filter:blur(4px) saturate(180%);
  border:1px solid var(--glass-border);
  box-shadow:var(--glass-rim),0 12px 26px rgba(0,0,0,.36);
  text-shadow:0 1px 4px rgba(0,0,0,.75);
  animation:cardEnter .25s ease-out both;transition:opacity .3s,transform .3s;
}
.toast.success{border-color:rgba(74,222,128,.6)}
.toast.error{border-color:rgba(248,113,113,.65)}
.toast.warn{border-color:rgba(251,191,36,.65)}
.toast.out{opacity:0;transform:translateY(8px)}

::-webkit-scrollbar{width:8px}
::-webkit-scrollbar-thumb{background:rgba(255,225,195,.25);border-radius:8px}
::-webkit-scrollbar-thumb:hover{background:rgba(255,190,130,.45)}
</style>
</head>
<body>
<div class="bg"></div><div class="bg-dim"></div>
<div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div><div class="shine"></div>

<svg width="0" height="0" style="position:absolute" aria-hidden="true">
  <filter id="liquid">
    <feTurbulence type="fractalNoise" baseFrequency=".012" numOctaves="2" seed="3" result="n"/>
    <feDisplacementMap in="SourceGraphic" in2="n" scale="40"/>
  </filter>
</svg>
<div id="toasts"></div>

<div class="app">
  <div class="main">
    <div class="glass left">
      <div class="sec-title">📁 CSV &amp; PENGIRIMAN</div>
      <div class="filebox" id="fileLabel">Belum ada file dipilih...</div>
      <button class="btn primary" id="btnAuto">⚡ AMBIL CSV TERBARU (OTOMATIS)</button>
      <button class="btn" id="btnBrowse">CARI FILE CSV (MANUAL)</button>
      <button class="btn danger" id="btnReset">🔄 RESET AKUMULASI HARI INI</button>

      <div class="hr"></div>
      <div class="sec-title">🎯 MODE PENGIRIMAN:</div>
      <label class="radio"><input type="radio" name="mode" value="1">1. Rider (Dedicated &amp; Plus)</label>
      <label class="radio"><input type="radio" name="mode" value="2">2. Driver</label>
      <label class="radio"><input type="radio" name="mode" value="3">3. Kurir Spesifik (Ceklis)</label>
      <label class="radio"><input type="radio" name="mode" value="4" checked>4. KIRIM SEMUA</label>

      <div class="sub-row">
        <span class="sub" style="margin:0">👇 PILIH KURIR (MODE 3)</span>
        <div class="sel-actions">
          <span class="sel-pill" id="selCount">0 dipilih</span>
          <button type="button" class="mini-btn" id="btnSelAll">All</button>
          <button type="button" class="mini-btn" id="btnSelClear">Clr</button>
        </div>
      </div>
      <input type="text" class="searchbox" id="courierSearch" placeholder="🔍 Cari nama kurir...">
      <div class="courier-list" id="courierList"></div>

      <label class="check dry"><input type="checkbox" id="dry" checked>Mode Simulasi (Dry Run)</label>
    </div>

    <div class="col">
      <div class="stats">
        <div class="stat"><div class="l">TRIP HARI INI</div><div class="v" id="sTrip">0</div></div>
        <div class="stat"><div class="l">PAKET RIDER</div><div class="v" id="sRider">0</div></div>
        <div class="stat"><div class="l">PAKET DRIVER</div><div class="v" id="sDriver">0</div></div>
        <div class="stat"><div class="l">KURIR AKTIF</div><div class="v" id="sCour">0</div></div>
      </div>
      <div class="glass chartpanel" id="chartPanel">
        <div class="chart-top">
          <div class="chart-title-wrap">
            <h2>PERBANDINGAN PAKET PER TRIP</h2>
            <span class="chart-ts" id="chartTs" style="display:none"></span>
          </div>
          <div class="status-filter-bar">
            <span class="status-label">FILTER STATUS:</span>
            <select class="status-select" id="statusFilter">
              <option value="ALL">Semua Status</option>
            </select>
          </div>
        </div>
        <div class="conveyor-wrap" id="conveyorWrap" aria-hidden="true">
          <div class="conveyor-belt"></div>
          <span class="conveyor-parcel" style="--pd:0s">📦</span>
          <span class="conveyor-parcel" style="--pd:-2.3s">📦</span>
          <div class="conveyor-track-line"></div>
        </div>
        <div class="tabs">
          <div class="tab on" id="tabRider">RIDER</div>
          <div class="tab" id="tabDriver">DRIVER</div>
          <div class="tab-ind" id="tabInd"></div>
        </div>
        <div class="ctitle" id="chartTitle"></div>
        <div class="chartscroll rider-mode" id="chart"></div>
        <div class="legend" id="legend"></div>
      </div>
    </div>

    <div class="col">
      <div class="glass eq" id="eqCard">
        <h3>⚖️ DRIVER EQUALIZER</h3>
        <div class="eqbody" id="eqBody"></div>
      </div>
      <div class="glass logbox">
        <div class="loghead">
          <div class="logtabs">
            <button type="button" class="logtab on" id="tabLog">💻 LOG TERMINAL</button>
            <button type="button" class="logtab" id="tabAi">🧠 OTAK AI</button>
          </div>
          <div class="logbtns">
            <button class="btn" id="btnAnim" title="Hidup/matikan animasi &amp; efek kaca (hemat GPU)">✨ FX: ON</button>
            <button class="btn" id="btnCopySummary">COPY REKAP</button>
            <button class="btn" id="btnClear">CLEAR</button>
          </div>
        </div>
        <div class="log" id="log"></div>
        <div class="ai-pane" id="aiPane">
          <div class="ai-feed" id="aiFeed"><span class="ts">Belum ada percakapan. Tanyakan kondisi tugas, kurir, atau rekap trip di bawah.</span></div>
          <div class="askrow">
            <input type="text" class="searchbox" id="askInput" placeholder="🧠 Tanya otak (kosong = jelaskan kondisi terakhir)">
            <button class="btn" id="btnAsk">🧠 TANYA</button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <button class="run" id="btnRun">EKSEKUSI 🚀 [DRY RUN]</button>
</div>

<div class="overlay" id="ov"><div class="glass modal">
  <h4 id="mTitle"></h4><p id="mText"></p>
  <div class="acts"><button class="btn" id="mCancel">Batal</button><button class="btn primary" id="mOk">OK</button></div>
</div></div>

<script>
const GROUPS = __GROUPS__;

const STATUS_PALETTE = {
  'processed':          { color: '#ff6a00', bg: 'linear-gradient(90deg, #fde047 0%, #ff6a00 55%, #ea580c 100%)' },
  'assigned':           { color: '#0284c7', bg: 'linear-gradient(90deg, #7dd3fc 0%, #0284c7 55%, #1d4ed8 100%)' },
  'partially assigned': { color: '#a855f7', bg: 'linear-gradient(90deg, #d8b4fe 0%, #a855f7 55%, #7e22ce 100%)' },
  'complete':           { color: '#10b981', bg: 'linear-gradient(90deg, #6ee7b7 0%, #10b981 55%, #047857 100%)' },
  'completed':          { color: '#10b981', bg: 'linear-gradient(90deg, #6ee7b7 0%, #10b981 55%, #047857 100%)' },
  'pre allocate':       { color: '#ec4899', bg: 'linear-gradient(90deg, #fbcfe8 0%, #ec4899 55%, #be185d 100%)' },
  'created':            { color: '#eab308', bg: 'linear-gradient(90deg, #fef08a 0%, #eab308 55%, #a16207 100%)' },
  'cancelled':          { color: '#ef4444', bg: 'linear-gradient(90deg, #fca5a5 0%, #ef4444 55%, #b91c1c 100%)' },
  'canceled':           { color: '#ef4444', bg: 'linear-gradient(90deg, #fca5a5 0%, #ef4444 55%, #b91c1c 100%)' },
  'returning':          { color: '#f97316', bg: 'linear-gradient(90deg, #fed7aa 0%, #f97316 55%, #9a3412 100%)' },
  'returned':           { color: '#f97316', bg: 'linear-gradient(90deg, #fed7aa 0%, #f97316 55%, #9a3412 100%)' }
};

const EXTRA_STATUS_PALETTE = [
  { color: '#14b8a6', bg: 'linear-gradient(90deg, #5eead4 0%, #14b8a6 55%, #0f766e 100%)' },
  { color: '#06b6d4', bg: 'linear-gradient(90deg, #67e8f9 0%, #06b6d4 55%, #0369a1 100%)' },
  { color: '#84cc16', bg: 'linear-gradient(90deg, #bef264 0%, #84cc16 55%, #3f6212 100%)' },
  { color: '#6366f1', bg: 'linear-gradient(90deg, #a5b4fc 0%, #6366f1 55%, #4338ca 100%)' },
  { color: '#d97706', bg: 'linear-gradient(90deg, #fcd34d 0%, #d97706 55%, #92400e 100%)' },
  { color: '#94a3b8', bg: 'linear-gradient(90deg, #cbd5e1 0%, #94a3b8 55%, #475569 100%)' }
];

function getStatusMeta(st){
  if(!st || st === 'ALL') {
    return { color: '#fdba74', bg: 'linear-gradient(90deg, #fed7aa 0%, #f97316 55%, #9a3412 100%)' };
  }
  const s = String(st).trim().toLowerCase();
  if(STATUS_PALETTE[s]) return STATUS_PALETTE[s];
  let hash = 0;
  for(let i = 0; i < s.length; i++) hash = ((hash << 5) - hash) + s.charCodeAt(i);
  return EXTRA_STATUS_PALETTE[Math.abs(hash) % EXTRA_STATUS_PALETTE.length];
}

const ASSIGNED_COLOR = STATUS_PALETTE['assigned'].bg;
const COMPLETE_COLOR = STATUS_PALETTE['complete'].bg;
const TRIP_GRADIENTS = [
  'linear-gradient(90deg, #fde047 0%, #ff6a00 55%, #ea580c 100%)',
  'linear-gradient(90deg, #67e8f9 0%, #06b6d4 55%, #0369a1 100%)',
  'linear-gradient(90deg, #f0abfc 0%, #c026d3 55%, #7e22ce 100%)',
  'linear-gradient(90deg, #fef08a 0%, #eab308 55%, #a16207 100%)',
  'linear-gradient(90deg, #fda4af 0%, #f43f5e 55%, #be123c 100%)',
  'linear-gradient(90deg, #bef264 0%, #84cc16 55%, #3f6212 100%)',
  'linear-gradient(90deg, #fed7aa 0%, #f97316 55%, #9a3412 100%)'
];

let S = {
  trip_count:0,last_update:'',riders:{},drivers:{},riders_by_trip:{},drivers_by_trip:{},
  riders_assigned:{},drivers_assigned:{},riders_complete:{},drivers_complete:{},
  riders_assigned_by_trip:{},drivers_assigned_by_trip:{},
  riders_complete_by_trip:{},drivers_complete_by_trip:{},
  couriers:[],file:'',
  status_filter:{statuses:[],riders_by_status:{},drivers_by_status:{},packages_by_status:{}}
};
let tab = 'rider', statusFilter = 'ALL', selected = new Set(), lastSeq = 0, sending = false, turboTimer = null, started = false;

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const title = s => String(s).toLowerCase().replace(/\b\w/g, c => c.toUpperCase());
const sum = o => Object.values(o).reduce((a,b)=>a+b,0);

function setAnim(on){
  document.body.classList.toggle('noanim', !on);
  const b = $('btnAnim');
  if(b) b.textContent = on ? '✨ FX: ON' : '✨ FX: OFF';
  try{ localStorage.setItem('anim', on ? '1' : '0'); }catch(e){}
}
function initAnim(){
  let on = true;
  try{ if(localStorage.getItem('anim') === '0') on = false; }catch(e){}
  setAnim(on);
}

function toast(msg, cls){
  const box = $('toasts');
  if(!box) return;
  while(box.children.length >= 3) box.firstChild.remove();
  const d = document.createElement('div');
  d.className = 'toast ' + (cls || '');
  d.textContent = msg.length > 110 ? msg.slice(0, 110) + '…' : msg;
  box.appendChild(d);
  setTimeout(() => { d.classList.add('out'); setTimeout(() => d.remove(), 300); }, 3200);
}
function maybeToast(text){
  const s = String(text).trim();
  if(s.includes('❌')) toast(s, 'error');
  else if(s.includes('⚠️')) toast(s, 'warn');
  else if((s.startsWith('✅') || s.startsWith('📊')) && !s.includes('Berhasil terkirim')) toast(s, 'success');
}

function skel(on){
  ['chart','sTrip','sRider','sDriver','sCour'].forEach(id => {
    const el = $(id);
    if(el) el.classList.toggle('skeleton', on);
  });
}

function syncConveyorWidth(){
  const wrap = $('conveyorWrap');
  if(!wrap) return;
  wrap.style.setProperty('--cw', `${Math.max(wrap.clientWidth, 400)}px`);
}

function boostConveyor(ms=2200){
  const wrap = $('conveyorWrap');
  if(!wrap || document.body.classList.contains('noanim')) return;
  syncConveyorWidth();
  wrap.classList.add('turbo');
  clearTimeout(turboTimer);
  turboTimer = setTimeout(() => wrap.classList.remove('turbo'), ms);
}

function triggerShockwave(el){
  if(!el || document.body.classList.contains('noanim')) return;
  el.classList.remove('recoil');
  void el.offsetWidth;
  el.classList.add('recoil');
  const ring = document.createElement('span');
  ring.className = 'shockwave';
  el.appendChild(ring);
  setTimeout(() => {
    ring.remove();
    el.classList.remove('recoil');
  }, 460);
  boostConveyor(2200);
}

function modal(t, text, opts={}){
  $('mTitle').textContent = t; $('mText').textContent = text;
  $('mOk').textContent = opts.ok || 'OK';
  $('mCancel').style.display = opts.noCancel ? 'none' : '';
  $('ov').classList.add('show');
  const close = () => $('ov').classList.remove('show');
  $('mOk').onclick = () => { close(); opts.onOk && opts.onOk(); };
  $('mCancel').onclick = () => { close(); opts.onCancel && opts.onCancel(); };
}

function syncRunButton(){
  const btn = $('btnRun');
  const isDry = $('dry') ? $('dry').checked : true;
  btn.classList.toggle('live-mode', !isDry);
  if(sending){
    btn.disabled = true;
    btn.textContent = 'Mengirim...';
    return;
  }
  btn.disabled = false;
  btn.textContent = isDry ? 'EKSEKUSI 🚀 [DRY RUN]' : 'EKSEKUSI 🚀 [KIRIM LIVE]';
}

function animateStatValue(el, next){
  const to = Number(next) || 0;
  const from = Number(el.dataset.v || 0);
  el.dataset.v = to;
  if(from === to || document.body.classList.contains('noanim')){
    el.textContent = to;
    return;
  }
  const t0 = performance.now(), dur = 450;
  el.style.transform = 'scale(1.12)';
  el.style.color = '#fed7aa';
  (function step(t){
    const p = Math.min((t - t0) / dur, 1);
    const e = 1 - Math.pow(1 - p, 3);
    el.textContent = Math.round(from + (to - from) * e);
    if(p < 1) requestAnimationFrame(step);
    else { el.textContent = to; el.style.transform = ''; el.style.color = ''; }
  })(t0);
}

function updateSelCount(){
  if($('selCount')) $('selCount').textContent = `${selected.size} dipilih`;
}

function renderStatusFilterOptions(){
  const sel = $('statusFilter');
  if(!sel) return;
  const sf = S.status_filter || {};
  const list = Array.isArray(sf.statuses) ? sf.statuses : [];
  const options = ['ALL', ...list];
  if(!options.includes(statusFilter)) statusFilter = 'ALL';
  sel.innerHTML = options.map(st => {
    const meta = getStatusMeta(st);
    const label = st === 'ALL' ? 'Semua Status' : st;
    return `<option value="${esc(st)}" style="color:${meta.color};background:#140e0c" ${st === statusFilter ? 'selected' : ''}>● ${esc(label)}</option>`;
  }).join('');
  const curMeta = getStatusMeta(statusFilter);
  sel.style.borderColor = curMeta.color;
  sel.style.color = statusFilter === 'ALL' ? '#ffffff' : curMeta.color;
  sel.style.boxShadow = statusFilter === 'ALL' ? 'none' : `0 0 8px ${curMeta.color}55`;
}

function getStatusColor(st){
  return getStatusMeta(st).bg;
}

function mergeCourierTotals(procMap, asgMap, compMap){
  const out = {};
  const names = new Set([...Object.keys(procMap||{}), ...Object.keys(asgMap||{}), ...Object.keys(compMap||{})]);
  names.forEach(n => {
    const v = ((procMap||{})[n]||0) + ((asgMap||{})[n]||0) + ((compMap||{})[n]||0);
    if(v > 0) out[n] = v;
  });
  return out;
}

function getFilteredTotals(){
  const sf = S.status_filter || {};
  const stLower = String(statusFilter || '').trim().toLowerCase();
  if(statusFilter === 'ALL'){
    const procR = S.riders || {}, procD = S.drivers || {};
    const assignedR = S.riders_assigned || {}, assignedD = S.drivers_assigned || {};
    const completeR = S.riders_complete || {}, completeD = S.drivers_complete || {};
    return {
      riders: mergeCourierTotals(procR, assignedR, completeR),
      drivers: mergeCourierTotals(procD, assignedD, completeD),
      procR, procD,
      byTripR: S.riders_by_trip || {}, byTripD: S.drivers_by_trip || {},
      assignedR, assignedD,
      completeR, completeD
    };
  }
  if(stLower === 'processed'){
    return {
      riders: S.riders || {}, drivers: S.drivers || {},
      procR: S.riders || {}, procD: S.drivers || {},
      byTripR: S.riders_by_trip || {}, byTripD: S.drivers_by_trip || {},
      assignedR: {}, assignedD: {}, completeR: {}, completeD: {}
    };
  }
  if(stLower === 'assigned'){
    return {
      riders: S.riders_assigned || {}, drivers: S.drivers_assigned || {},
      procR: {}, procD: {},
      byTripR: S.riders_assigned_by_trip || {}, byTripD: S.drivers_assigned_by_trip || {},
      assignedR: S.riders_assigned || {}, assignedD: S.drivers_assigned || {},
      completeR: {}, completeD: {}
    };
  }
  if(stLower === 'complete' || stLower === 'completed'){
    return {
      riders: S.riders_complete || {}, drivers: S.drivers_complete || {},
      procR: {}, procD: {},
      byTripR: S.riders_complete_by_trip || {}, byTripD: S.drivers_complete_by_trip || {},
      assignedR: {}, assignedD: {},
      completeR: S.riders_complete || {}, completeD: S.drivers_complete || {}
    };
  }
  const rMap = (sf.riders_by_status && sf.riders_by_status[statusFilter]) || {};
  const dMap = (sf.drivers_by_status && sf.drivers_by_status[statusFilter]) || {};
  return {
    riders: rMap, drivers: dMap,
    procR: {}, procD: {},
    byTripR: {}, byTripD: {},
    assignedR: {}, assignedD: {},
    completeR: {}, completeD: {}
  };
}

function updateStatsCards(){
  renderStatusFilterOptions();
  const filtered = getFilteredTotals();
  animateStatValue($('sTrip'), S.trip_count || 0);
  animateStatValue($('sRider'), sum(filtered.riders));
  animateStatValue($('sDriver'), sum(filtered.drivers));
  animateStatValue($('sCour'), Object.keys(filtered.riders).length + Object.keys(filtered.drivers).length);
  const tsEl = $('chartTs');
  if(tsEl){
    if(S.last_update){
      tsEl.style.display = '';
      tsEl.textContent = `Update: ${S.last_update} WIB`;
    } else {
      tsEl.style.display = 'none';
    }
  }
}

function render(){
  $('fileLabel').textContent = S.file || 'Belum ada file dipilih...';
  updateStatsCards();
  renderCouriers(); renderChart(); renderEq(); syncRunButton(); syncConveyorWidth();
  skel(false);
}

function getFilteredCouriers(){
  const q = ($('courierSearch') ? $('courierSearch').value : '').trim().toLowerCase();
  return q ? S.couriers.filter(n => n.toLowerCase().includes(q)) : S.couriers;
}

function renderCouriers(){
  const box = $('courierList');
  if(!S.couriers.length){
    selected.clear();
    updateSelCount();
    box.innerHTML = '<div class="empty">Belum ada data CSV dimuat...</div>';
    return;
  }
  selected = new Set([...selected].filter(n => S.couriers.includes(n)));
  updateSelCount();
  const filtered = getFilteredCouriers();
  if(!filtered.length){
    box.innerHTML = '<div class="empty">Kurir tidak ditemukan...</div>';
    return;
  }
  box.innerHTML = filtered.map(n =>
    `<label class="check"><input type="checkbox" data-n="${esc(n)}" ${selected.has(n)?'checked':''}>${esc(n)}</label>`).join('');
  box.querySelectorAll('input').forEach(i => i.onchange = () => {
    i.checked ? selected.add(i.dataset.n) : selected.delete(i.dataset.n);
    updateSelCount();
    markPickedRows();
  });
}

function sortByGroup(total){
  const out = [], used = new Set();
  GROUPS.forEach(g => {
    g.members.filter(m => m in total).map(m => [m,total[m],g]).sort((a,b)=>a[1]-b[1])
      .forEach(x => { out.push(x); used.add(x[0]); });
  });
  Object.entries(total).filter(([k]) => !used.has(k)).sort((a,b)=>a[1]-b[1]).forEach(([k,v]) => out.push([k,v,null]));
  return out;
}

function markPickedRows(){
  document.querySelectorAll('#chart .row').forEach(r => {
    const nm = r.dataset.name;
    r.classList.toggle('picked', !!nm && selected.has(nm));
  });
}

function attachRowClicks(){
  document.querySelectorAll('#chart .row').forEach(r => {
    r.onclick = () => {
      const nm = r.dataset.name;
      if(!nm) return;
      const radio = document.querySelector('input[name=mode][value="3"]');
      if(radio) radio.checked = true;
      if(selected.has(nm)){ selected.delete(nm); toast('Dilepas: ' + nm, 'warn'); }
      else { selected.add(nm); toast('Dipilih: ' + nm + ' (Mode 3)', 'success'); }
      renderCouriers();
      markPickedRows();
    };
  });
  markPickedRows();
}

function renderChart(animateTab=false){
  const isRider = tab === 'rider';
  const filteredData = getFilteredTotals();
  const byTrip = isRider ? filteredData.byTripR : filteredData.byTripD;
  const assignedMap = isRider ? filteredData.assignedR : filteredData.assignedD;
  const completeMap = isRider ? filteredData.completeR : filteredData.completeD;
  const total = isRider ? filteredData.riders : filteredData.drivers;
  const stSuffix = statusFilter === 'ALL' ? ' [Semua Status]' : ` [Status: ${statusFilter}]`;
  $('chartTitle').textContent = (isRider ? 'Distribusi Paket Rider per Status & Trip' : 'Distribusi Paket Driver 4WH per Status & Trip') + stSuffix;
  const chart = $('chart'), legend = $('legend');
  chart.className = 'chartscroll ' + (isRider ? 'rider-mode' : 'driver-mode');
  if(animateTab && !document.body.classList.contains('noanim')){
    chart.classList.remove('switching');
    void chart.offsetWidth;
    chart.classList.add('switching');
  }

  if(!Object.keys(total).length){
    chart.innerHTML = '<div class="noData">Belum ada data untuk ditampilkan pada filter ini.</div>'; legend.innerHTML = ''; return;
  }
  const trips = [...new Set(Object.values(byTrip).flatMap(t => Object.keys(t)))]
    .sort((a,b) => parseInt(a.replace(/\D/g,'')) - parseInt(b.replace(/\D/g,'')));
  const items = isRider
    ? Object.entries(total).sort((a,b)=>b[1]-a[1]).map(([k,v]) => [k,v,null])
    : sortByGroup(total);
  const max = Math.max(...items.map(i => i[1]), 1);
  const statusBg = getStatusColor(statusFilter);
  const stLower = String(statusFilter || '').trim().toLowerCase();
  const isProcFilter = stLower === 'processed';

  let anyProc = false, anyAsg = false, anyComp = false;
  const tripSums = {};
  trips.forEach(t => { tripSums[t] = 0; });

  chart.innerHTML = items.map(([name, tot, grp], idx) => {
    let segs = '';
    const hasTrips = trips.length > 0 && byTrip[name] && Object.keys(byTrip[name]).length > 0;
    if(statusFilter === 'ALL'){
      const tripSegs = trips.map((t, ti) => {
        const v = (byTrip[name] || {})[t] || 0;
        if(!v) return '';
        anyProc = true;
        tripSums[t] = (tripSums[t] || 0) + v;
        const bgStyle = TRIP_GRADIENTS[ti % TRIP_GRADIENTS.length];
        return `<div class="seg" title="${esc(t)} • Processed: ${v} pkt" style="flex:${v} 0 0;background:${bgStyle}"></div>`;
      }).join('');
      const vAsg = assignedMap[name] || 0;
      const vComp = completeMap[name] || 0;
      if(vAsg > 0) anyAsg = true;
      if(vComp > 0) anyComp = true;
      const asgSeg = vAsg > 0 ? `<div class="seg" title="Assigned: ${vAsg} pkt" style="flex:${vAsg} 0 0;background:${ASSIGNED_COLOR}"></div>` : '';
      const compSeg = vComp > 0 ? `<div class="seg" title="Complete: ${vComp} pkt" style="flex:${vComp} 0 0;background:${COMPLETE_COLOR}"></div>` : '';
      segs = tripSegs + asgSeg + compSeg;
    } else if(isProcFilter && hasTrips){
      segs = trips.map((t, ti) => {
        const v = (byTrip[name] || {})[t] || 0;
        if(!v) return '';
        tripSums[t] = (tripSums[t] || 0) + v;
        const bgStyle = TRIP_GRADIENTS[ti % TRIP_GRADIENTS.length];
        return `<div class="seg" title="${esc(t)} • ${esc(statusFilter)}: ${v} pkt" style="flex:${v} 0 0;background:${bgStyle}"></div>`;
      }).join('');
    } else if(hasTrips){
      segs = trips.map((t, ti) => {
        const v = (byTrip[name] || {})[t] || 0;
        if(!v) return '';
        tripSums[t] = (tripSums[t] || 0) + v;
        const borderR = ti < trips.length - 1 ? 'border-right:1px solid rgba(0,0,0,.45);' : '';
        return `<div class="seg" title="${esc(t)} • ${esc(statusFilter)}: ${v} pkt" style="flex:${v} 0 0;background:${statusBg};${borderR}"></div>`;
      }).join('');
    } else {
      segs = `<div class="seg" title="Status ${esc(statusFilter)}: ${tot} pkt" style="flex:${tot} 0 0;background:${statusBg}"></div>`;
    }
    const nameColor = grp ? grp.accent : '#fff8f0';
    const shimmerDelay = `${(idx % 6) * 0.45}s`;
    const tripBreakdownTxt = trips.map(t => (byTrip[name]||{})[t] ? `${t}: ${(byTrip[name]||{})[t]}` : '').filter(Boolean).join(' + ');
    const totLabel = (trips.length > 1 && tripBreakdownTxt) ? `${tot} (${tripBreakdownTxt})` : `${tot}`;
    return `<div class="row" data-name="${esc(name)}" title="Klik untuk pilih kurir (Mode 3)"><div class="n" style="color:${nameColor}" title="${esc(name)}">${esc(title(name))}</div>
      <div class="track"><div class="bar" style="width:${(tot/max*58).toFixed(1)}%;--sd:${shimmerDelay}">${segs}</div>
      <span class="tot">${esc(totLabel)}</span></div></div>`;
  }).join('');
  attachRowClicks();

  const parts = [];
  if(statusFilter !== 'ALL'){
    const curMeta = getStatusMeta(statusFilter);
    if(isProcFilter && trips.length > 0){
      trips.forEach((t, i) => {
        parts.push(`<span><i style="background:${TRIP_GRADIENTS[i % TRIP_GRADIENTS.length]}"></i>${esc(t)} (${esc(statusFilter)}: ${tripSums[t] || 0} pkt)</span>`);
      });
    } else if(trips.length > 0){
      const tripDetailStr = trips.map(t => `${t}: ${tripSums[t] || 0} pkt`).join(' | ');
      parts.push(`<span style="color:${curMeta.color}"><i style="background:${statusBg}"></i>Status: ${esc(statusFilter)} (${sum(total)} pkt — ${esc(tripDetailStr)})</span>`);
    } else {
      parts.push(`<span style="color:${curMeta.color}"><i style="background:${statusBg}"></i>Status: ${esc(statusFilter)} (${sum(total)} pkt)</span>`);
    }
  } else {
    if(anyProc){
      trips.forEach((t, i) => {
        parts.push(`<span><i style="background:${TRIP_GRADIENTS[i % TRIP_GRADIENTS.length]}"></i>${esc(t)} Processed (${tripSums[t] || 0} pkt)</span>`);
      });
    }
    if(anyAsg){
      parts.push(`<span style="color:#7dd3fc"><i style="background:${ASSIGNED_COLOR}"></i>Assigned (${sum(assignedMap)} pkt)</span>`);
    }
    if(anyComp){
      parts.push(`<span style="color:#6ee7b7"><i style="background:${COMPLETE_COLOR}"></i>Complete (${sum(completeMap)} pkt)</span>`);
    }
  }
  if(!isRider){
    GROUPS.forEach(g => {
      parts.push(`<span><i style="background:${g.accent};border-radius:50%"></i>Nama: ${esc(g.name)}</span>`);
    });
  }
  legend.innerHTML = parts.join('');
}

function diffText(present){
  if(present.length < 2) return '';
  const d = [];
  for(let i=0;i<present.length;i++) for(let j=i+1;j<present.length;j++){
    const [na,ca]=present[i], [nb,cb]=present[j];
    if(ca>cb) d.push(`${title(na)} ${ca-cb}> ${title(nb)}`);
    else if(cb>ca) d.push(`${title(nb)} ${cb-ca}> ${title(na)}`);
  }
  return d.length ? d.join(' | ') : 'Selisih: 0 (Seimbang)';
}

function renderEq(){
  const card = $('eqCard'), body = $('eqBody'), dt = S.drivers;
  const vals = Object.values(dt);
  if(!vals.length){
    body.innerHTML = '<div class="empty">Belum ada data Driver berstatus \'Processed\' hari ini.</div>';
    card.style.borderColor = '';
    card.classList.remove('alert-pulse');
    return;
  }
  const maxDiff = vals.length >= 2 ? Math.max(...vals) - Math.min(...vals) : 0;
  let status, color;
  if(vals.length >= 2 && maxDiff > 3){
    status = `⚠️ SELISIH TERBESAR: ${maxDiff} PKT (> 3)`;
    color = '#fca5a5';
    card.style.borderColor = 'rgba(248,113,113,.50)';
    card.classList.add('alert-pulse');
  } else {
    status = `✅ KESEIMBANGAN TERJAGA (Max Selisih: ${maxDiff})`;
    color = '#4ade80';
    card.style.borderColor = 'rgba(74,222,128,.38)';
    card.classList.remove('alert-pulse');
  }

  let groupsHtml = '';
  const used = new Set();
  GROUPS.forEach(g => {
    const present = g.members.filter(m => m in dt).map(m => [m, dt[m]]);
    if(!present.length) return;
    present.forEach(([m]) => used.add(m));
    groupsHtml += `<div class="grp"><div class="gn">${esc(g.name)}</div>` +
      present.map(([m,c]) => `<div class="m">• ${esc(title(m))}: ${c} Pkt</div>`).join('') +
      `<div class="d">${esc(diffText(present))}</div></div>`;
  });
  const extra = Object.entries(dt).filter(([k]) => !used.has(k));
  if(extra.length){
    groupsHtml += `<div class="grp"><div class="gn" style="color:#d6d3d1">Driver Lainnya</div>` +
      extra.map(([m,c]) => `<div class="m">• ${esc(title(m))}: ${c} Pkt</div>`).join('') + `</div>`;
  }
  body.innerHTML = `<div class="eqstatus" style="color:${color}">${status}</div><div class="eqgroups">${groupsHtml}</div>`;
}

function buildSummaryText(){
  const riderTot = sum(S.riders);
  const driverTot = sum(S.drivers);
  const courTot = Object.keys(S.riders).length + Object.keys(S.drivers).length;
  const dVals = Object.values(S.drivers);
  const maxDiff = dVals.length >= 2 ? Math.max(...dVals) - Math.min(...dVals) : 0;
  return [
    `Rekap Harian (${new Date().toISOString().slice(0,10)})`,
    `Trip: ${S.trip_count} | Rider: ${riderTot} Pkt | Driver: ${driverTot} Pkt | Kurir Aktif: ${courTot}`,
    `Max Selisih Driver: ${maxDiff} Pkt`
  ].join('\n');
}

async function copySummary(){
  const txt = buildSummaryText();
  const btn = $('btnCopySummary');
  try{
    if(navigator.clipboard && navigator.clipboard.writeText){
      await navigator.clipboard.writeText(txt);
    } else {
      const ta = document.createElement('textarea');
      ta.value = txt; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); document.body.removeChild(ta);
    }
    if(btn){
      triggerShockwave(btn);
      const orig = btn.textContent;
      btn.textContent = 'COPIED ✓';
      setTimeout(() => { btn.textContent = orig; }, 1200);
    }
    toast('Rekap disalin ke clipboard', 'success');
  }catch(e){}
}

function classify(t){
  if(t.startsWith('🧠')) return 'info';
  if(t.includes('❌')||t.includes('Gagal')||t.includes('Error')||t.includes('error')) return 'error';
  if(t.includes('⚠️')||t.includes('DRY RUN')||t.includes('Dibatalkan')) return 'warn';
  if(t.includes('✅')||t.includes('Berhasil')) return 'success';
  if(t.includes('🚀')||t.includes('📊')||t.includes('🔄')||t.includes('🔁')) return 'info';
  return 'default';
}

async function pollLogs(){
  if(!window.pywebview || !window.pywebview.api) return;
  try{
    const r = await pywebview.api.get_logs(lastSeq);
    if(r && r.logs && r.logs.length){
      const box = $('log');
      const aiFeed = $('aiFeed');
      r.logs.forEach(l => {
        lastSeq = Math.max(lastSeq, l.seq);
        if(l.text.startsWith('🧠') || l.text.startsWith('❌ LLM_') || l.text.startsWith('❌ API membalas') || l.text.startsWith('❌ Model tidak') || l.text.startsWith('❌ Gagal menghubungi model')){
          if(aiFeed){
            if(aiFeed.dataset.empty !== '0'){ aiFeed.innerHTML = ''; aiFeed.dataset.empty = '0'; }
            const cls = l.text.startsWith('❌') ? 't-error' : 'ai-msg-a';
            aiFeed.insertAdjacentHTML('beforeend', `<div class="log-line ${cls}"><span class="ts">[${l.ts}] </span>${esc(l.text)}</div>`);
            aiFeed.scrollTop = aiFeed.scrollHeight;
          }
        } else {
          box.insertAdjacentHTML('beforeend', `<span class="log-line"><span class="ts">[${l.ts}] </span><span class="t-${classify(l.text)}">${esc(l.text)}</span></span>\n`);
          maybeToast(l.text);
        }
      });
      box.scrollTop = box.scrollHeight;
    }
    if(r && r.sending !== sending){
      sending = r.sending;
      syncRunButton();
    }
  }catch(e){}
}

async function refresh(){
  if(!window.pywebview || !window.pywebview.api) return;
  try{
    const st = await pywebview.api.get_state();
    if(st){ S = st; }
  }catch(e){}
  render();
}

async function execute(confirmed){
  if(!window.pywebview || !window.pywebview.api) return;
  const mode = document.querySelector('input[name=mode]:checked').value;
  const r = await pywebview.api.execute(mode, [...selected], $('dry').checked, !!confirmed);
  if(r.status === 'warn') modal('Peringatan', r.message, {noCancel:true});
  else if(r.status === 'need_confirm')
    modal('Konfirmasi KIRIM BETULAN', r.message, {ok:'Kirim', onOk:() => execute(true), onCancel:() => pywebview.api.cancel_notice()});
  pollLogs();
}

function init(){
  if(started) return;
  started = true;
  initAnim();
  render();
  syncConveyorWidth();
  window.addEventListener('resize', syncConveyorWidth);

  document.addEventListener('mousemove', e => {
    if(document.body.classList.contains('noanim')) return;
    const g = e.target.closest && e.target.closest('.glass');
    if(!g) return;
    const r = g.getBoundingClientRect();
    g.style.setProperty('--mx', (e.clientX - r.left) + 'px');
    g.style.setProperty('--my', (e.clientY - r.top) + 'px');
  });

  if($('btnAnim')) $('btnAnim').onclick = () => {
    const nowOff = document.body.classList.contains('noanim');
    setAnim(nowOff);
    toast(nowOff ? 'Efek & animasi dinyalakan' : 'Mode hemat: efek & animasi dimatikan', 'warn');
  };

  if($('statusFilter')) $('statusFilter').onchange = e => {
    statusFilter = e.target.value;
    updateStatsCards();
    renderChart(true);
  };
  if($('dry')) $('dry').onchange = syncRunButton;
  if($('courierSearch')) $('courierSearch').oninput = () => renderCouriers();
  if($('btnSelAll')) $('btnSelAll').onclick = () => {
    getFilteredCouriers().forEach(n => selected.add(n));
    renderCouriers();
    markPickedRows();
  };
  if($('btnSelClear')) $('btnSelClear').onclick = () => {
    selected.clear();
    renderCouriers();
    markPickedRows();
  };
  if($('btnCopySummary')) $('btnCopySummary').onclick = copySummary;
  $('tabRider').onclick = () => {
    tab='rider'; $('tabRider').classList.add('on'); $('tabDriver').classList.remove('on');
    $('tabInd').classList.remove('r'); renderChart(true);
  };
  $('tabDriver').onclick = () => {
    tab='driver'; $('tabDriver').classList.add('on'); $('tabRider').classList.remove('on');
    $('tabInd').classList.add('r'); renderChart(true);
  };
  $('btnAuto').onclick = async () => {
    triggerShockwave($('btnAuto'));
    skel(true);
    if(window.pywebview && window.pywebview.api){
      S = await pywebview.api.load_latest_csv();
    }
    render(); pollLogs();
  };
  $('btnBrowse').onclick = async () => {
    triggerShockwave($('btnBrowse'));
    skel(true);
    if(window.pywebview && window.pywebview.api){
      S = await pywebview.api.browse_file();
    }
    render(); pollLogs();
  };
  $('btnReset').onclick = () => modal('Konfirmasi Reset', 'Apakah Anda yakin ingin menghapus data akumulasi hari ini?', {
    ok:'Ya, Reset', onOk: async () => {
      if(window.pywebview && window.pywebview.api){
        S = await pywebview.api.reset_daily();
      }
      selected.clear();
      if($('courierSearch')) $('courierSearch').value = '';
      render(); pollLogs();
    } });

  let rightTab = 'log';
  function switchRightTab(next){
    rightTab = next;
    const isAi = next === 'ai';
    $('tabLog').classList.toggle('on', !isAi);
    $('tabAi').classList.toggle('on', isAi);
    $('log').style.display = isAi ? 'none' : '';
    $('aiPane').classList.toggle('on', isAi);
    if(isAi && $('askInput')) $('askInput').focus();
  }
  if($('tabLog')) $('tabLog').onclick = () => switchRightTab('log');
  if($('tabAi')) $('tabAi').onclick = () => switchRightTab('ai');

  if($('btnAsk')) $('btnAsk').onclick = async () => {
    triggerShockwave($('btnAsk'));
    switchRightTab('ai');
    const q = ($('askInput').value || '').trim();
    const aiFeed = $('aiFeed');
    if(aiFeed){
      if(aiFeed.dataset.empty !== '0'){ aiFeed.innerHTML = ''; aiFeed.dataset.empty = '0'; }
      aiFeed.insertAdjacentHTML('beforeend', `<div class="ai-msg-q">&gt; ${esc(q || 'Jelaskan kondisi terakhir')}</div>`);
      aiFeed.scrollTop = aiFeed.scrollHeight;
    }
    if(window.pywebview && window.pywebview.api){
      await pywebview.api.ask_brain(q);
      $('askInput').value = '';
    }
    pollLogs();
  };
  if($('askInput')) $('askInput').onkeydown = e => { if(e.key === 'Enter') $('btnAsk').click(); };
  $('btnClear').onclick = () => {
    if(rightTab === 'ai'){
      const aiFeed = $('aiFeed');
      if(aiFeed){
        aiFeed.innerHTML = '<span class="ts">Belum ada percakapan. Tanyakan kondisi tugas, kurir, atau rekap trip di bawah.</span>';
        delete aiFeed.dataset.empty;
      }
    } else {
      $('log').innerHTML = '';
    }
  };
  $('btnRun').onclick = () => {
    triggerShockwave($('btnRun'));
    execute(false);
  };
  refresh(); pollLogs();
  setInterval(pollLogs, 500);
}

window.addEventListener('pywebviewready', init);
window.addEventListener('DOMContentLoaded', () => {
  render();
  setTimeout(() => {
    if(window.pywebview && window.pywebview.api) init();
  }, 600);
});
</script>
</body>
</html>
"""


def build_html():
    """Menyisipkan konfigurasi kelompok driver ke dalam HTML."""
    return HTML.replace("__GROUPS__", json.dumps(DRIVER_GROUPS))


if __name__ == "__main__":
    api = Api()
    webview.create_window(
        "SPX Express Share AT Automation & AI Operations Assistant",
        html=build_html(),
        js_api=api,
        width=1280,
        height=750,
        min_size=(1024, 600),
        background_color="#080402",
    )
    webview.start(debug=False)