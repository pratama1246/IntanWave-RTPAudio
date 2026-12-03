import logging
import zoneinfo
from datetime import date, datetime, time, timedelta
from pathlib import Path
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from app.database import get_db, log_event, get_settings, parse_groups
from app.config import DEFAULT_MULTICAST_IP, DEFAULT_MULTICAST_PORT, AUDIO_DIR
from app.audio_engine import audio_engine

logger = logging.getLogger("pa_scheduler")
JAKARTA_TZ = zoneinfo.ZoneInfo("Asia/Jakarta")
scheduler = AsyncIOScheduler(timezone=JAKARTA_TZ)
PREWARM_MS = 1000
PREWARM_OFFSET = timedelta(milliseconds=PREWARM_MS)


class PrewarmTrigger(BaseTrigger):
    def __init__(self, trigger: BaseTrigger):
        self.trigger = trigger

    def get_next_fire_time(self, previous_fire_time, now):
        previous = previous_fire_time + PREWARM_OFFSET if previous_fire_time is not None else None
        fire_time = self.trigger.get_next_fire_time(previous, now + PREWARM_OFFSET)
        return fire_time - PREWARM_OFFSET if fire_time is not None else None


def once_fire_time(once_date: str, time_str: str) -> datetime:
    return datetime.combine(date.fromisoformat(once_date), time.fromisoformat(time_str), JAKARTA_TZ)


def trigger_schedule_job(schedule_id: int, force: bool = False, once_at: datetime | None = None):
    """Fungsi yang dipanggil saat alarm scheduler jatuh tempo atau dipicu manual."""
    with get_db() as conn:
        query = """
            SELECT s.*, a.file_path, a.display_name, a.filename, a.category, a.duration AS audio_duration
            FROM schedules s
            JOIN audio_files a ON s.audio_file_id = a.id
            WHERE s.id = ?
        """
        if not force:
            query += " AND s.enabled = 1"
        row = conn.execute(query, (schedule_id,)).fetchone()
        if row and not force and (row["schedule_type"] == "once" or once_at is not None):
            if (
                row["schedule_type"] != "once" or not row["once_date"]
                or once_fire_time(row["once_date"], row["time_str"]) != once_at
            ):
                return
            # Consume the occurrence before dispatch so reloads cannot play it twice.
            claimed = conn.execute("""
                UPDATE schedules SET enabled = 0
                WHERE id = ? AND enabled = 1 AND schedule_type = 'once'
                  AND once_date = ? AND time_str = ?
            """, (schedule_id, row["once_date"], row["time_str"])).rowcount
            conn.commit()
            if not claimed:
                return

    if not row:
        return

    # Pastikan file path valid lintas platform (Linux Docker vs Windows Host)
    fpath = AUDIO_DIR / row["filename"]
    if not fpath.exists():
        stored_path = Path(row["file_path"])
        if stored_path.exists():
            fpath = stored_path
        else:
            log_event("SCHEDULE_ERROR", f"Berkas fisik '{row['filename']}' tidak ditemukan di storage", level="ERROR")
            return

    log_event("SCHEDULE_TRIGGERED", f"Memutar jadwal {'manual' if force else 'otomatis'}: '{row['name']}' ({row['display_name']})")
    try:
        tmode = row["target_mode"] if "target_mode" in row.keys() else "all"
        tgroup = row["target_group"] if "target_group" in row.keys() else (row["target_zone"] if "target_zone" in row.keys() else "")
        tspk_id = row["target_speaker_id"] if "target_speaker_id" in row.keys() else 0

        target_endpoints = None
        target_desc = "Semua Speaker"

        raw_groups = []
        if tgroup:
            raw_groups.extend([g.strip() for g in tgroup.replace("[","").replace("]","").replace('"','').split(",") if g.strip()])
        target_groups = list(dict.fromkeys(raw_groups))

        raw_ids = []
        if tspk_id:
            raw_ids.append(int(tspk_id))
        tspk_ids_str = row["target_speakers"] if "target_speakers" in row.keys() else ""
        if tspk_ids_str:
            for x in str(tspk_ids_str).split(","):
                if x.strip().isdigit():
                    raw_ids.append(int(x.strip()))
        target_speaker_ids = list(dict.fromkeys(raw_ids))

        is_all_mode = (tmode == "all" and not target_groups and not target_speaker_ids)
        enable_multicast = bool(row["target_multicast"]) and is_all_mode
        enable_local = bool(row["target_local"])

        if not is_all_mode:
            matching_dict = {}
            with get_db() as conn:
                all_spk_rows = conn.execute("SELECT id, name, ip_address, port, groups, zone FROM speakers WHERE enabled = 1 AND ip_address NOT LIKE 'pending-%'").fetchall()
                if target_groups:
                    for r in all_spk_rows:
                        grps = parse_groups(r["groups"] or r["zone"])
                        if any(tg.lower() in [x.lower() for x in grps] or (r["zone"] and r["zone"].lower() == tg.lower()) for tg in target_groups):
                            matching_dict[r["id"]] = r
                if target_speaker_ids:
                    for r in all_spk_rows:
                        if r["id"] in target_speaker_ids:
                            matching_dict[r["id"]] = r

            if matching_dict:
                target_endpoints = [f"{r['ip_address']}:{r['port']}" for r in matching_dict.values()]
                desc_parts = []
                if target_groups:
                    desc_parts.append(f"{len(target_groups)} Group ({', '.join(target_groups)})")
                if target_speaker_ids:
                    spk_names = [r["name"] for r in matching_dict.values() if r["id"] in target_speaker_ids]
                    if len(target_speaker_ids) == 1 and spk_names:
                        desc_parts.append(f"Speaker {spk_names[0]}")
                    else:
                        desc_parts.append(f"{len(target_speaker_ids)} Speaker")
                target_desc = " + ".join(desc_parts) + f" ({len(target_endpoints)} Speaker)"
            else:
                log_event("SCHEDULE_WARNING", f"Target speaker/group untuk jadwal '{row['name']}' tidak ditemukan atau sedang offline. Siaran dibatalkan.")
                return

        if is_all_mode:
            with get_db() as conn:
                sp_rows = conn.execute("SELECT ip_address, port FROM speakers WHERE enabled = 1 AND ip_address NOT LIKE 'pending-%'").fetchall()
                settings = get_settings()
                mc_ip = settings.get("multicast_ip", DEFAULT_MULTICAST_IP)
                mc_port = settings.get("multicast_port", str(DEFAULT_MULTICAST_PORT))
                target_endpoints = [f"{r['ip_address']}:{r['port']}" for r in sp_rows]
                if enable_multicast:
                    target_endpoints.append(f"{mc_ip}:{mc_port}")
                multicast_desc = " & Multicast" if enable_multicast else ""
                target_desc = f"Semua Speaker ({len(sp_rows)} Speaker{multicast_desc})"

        cat = row["category"] if "category" in row.keys() else "biasa"
        audio_engine.play(
            file_path=str(fpath.resolve()),
            title=f"[Jadwal] {row['name']}",
            enable_multicast=enable_multicast,
            enable_local=enable_local,
            target_endpoints=target_endpoints,
            target_desc=target_desc,
            category=cat,
            is_manual=False,
            prewarm_ms=0 if force else PREWARM_MS,
            audio_duration=None if force else (row["audio_duration"] or 0.0),
        )
    except Exception as e:
        log_event("SCHEDULE_ERROR", f"Gagal mengeksekusi jadwal '{row['name']}': {e}", level="ERROR")

def reload_schedules():
    """Membaca ulang semua jadwal dari database dan mendaftarkan ke APScheduler."""
    scheduler.remove_all_jobs()
    
    with get_db() as conn:
        schedules = conn.execute("""
            SELECT * FROM schedules WHERE enabled = 1
        """).fetchall()

    total_jobs = 0
    for s in schedules:
        stype = s["schedule_type"]

        if stype == "once":
            if not s["once_date"]:
                continue
            once_at = once_fire_time(s["once_date"], s["time_str"])
            run_date = once_at - PREWARM_OFFSET
            if run_date < datetime.now(JAKARTA_TZ):
                continue
            scheduler.add_job(
                trigger_schedule_job,
                trigger=DateTrigger(run_date=run_date),
                args=[s["id"], False, once_at],
                id=f"schedule_{s['id']}_once",
                replace_existing=True,
            )
            total_jobs += 1
            continue
        
        # Mode interval tidak memerlukan multi-jam
        if stype == "interval":
            hours = s["interval_hours"] or 2
            trigger = IntervalTrigger(hours=hours, timezone=JAKARTA_TZ)
            scheduler.add_job(
                trigger_schedule_job,
                trigger=PrewarmTrigger(trigger),
                args=[s["id"]],
                id=f"schedule_{s['id']}_interval",
                replace_existing=True
            )
            total_jobs += 1
            continue

        # Mendukung multi-time (misal: "08:00, 11:00, 15:00")
        raw_times = [t.strip() for t in (s["time_str"] or "08:00").split(",") if t.strip()]
        if not raw_times:
            raw_times = ["08:00"]

        for idx, t_str in enumerate(raw_times):
            job_id = f"schedule_{s['id']}_{idx}"
            time_parts = t_str.split(":")
            try:
                hour = int(time_parts[0]) if len(time_parts) > 0 else 0
                minute = int(time_parts[1]) if len(time_parts) > 1 else 0
            except ValueError:
                continue

            trigger = None
            if stype == "daily":
                trigger = CronTrigger(hour=hour, minute=minute, timezone=JAKARTA_TZ)
            elif stype in ("weekdays", "custom", "days"):
                dow = s["days_of_week"] if "days_of_week" in s.keys() and s["days_of_week"] else None
                days = dow.strip() if dow and dow.strip() else ("mon-fri" if stype == "weekdays" else "*")
                trigger = CronTrigger(day_of_week=days, hour=hour, minute=minute, timezone=JAKARTA_TZ)

            if trigger:
                scheduler.add_job(
                    trigger_schedule_job,
                    trigger=PrewarmTrigger(trigger),
                    args=[s["id"]],
                    id=job_id,
                    replace_existing=True
                )
                total_jobs += 1

    log_event("SCHEDULER_RELOADED", f"{len(schedules)} jadwal aktif dimuat ({total_jobs} trigger waktu terdaftar).")
