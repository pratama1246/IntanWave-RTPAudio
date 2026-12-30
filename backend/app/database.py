import sqlite3
import json
from contextlib import contextmanager
from datetime import datetime
from typing import List, Optional, Dict, Any
from app.config import DB_PATH

def _parse_legacy_groups(val: Any) -> List[str]:
    """Helper konversi string/list/json ke List[str] nama group lama untuk migrasi jadwal."""
    if not val:
        return []
    items = []
    if isinstance(val, (list, tuple, set)):
        for x in val:
            if isinstance(x, str):
                items.extend([p.strip() for p in x.split(",") if p.strip()])
            elif x:
                items.append(str(x).strip())
    elif isinstance(val, str):
        v = val.strip()
        if not v:
            return []
        if v.startswith("[") and v.endswith("]"):
            try:
                parsed = json.loads(v)
                if isinstance(parsed, list):
                    for x in parsed:
                        if isinstance(x, str):
                            items.extend([p.strip() for p in x.split(",") if p.strip()])
                        elif x:
                            items.append(str(x).strip())
                else:
                    items.extend([p.strip() for p in str(parsed).split(",") if p.strip()])
            except Exception:
                items.extend([x.strip() for x in v.strip("[]").split(",") if x.strip()])
        else:
            items.extend([x.strip() for x in v.split(",") if x.strip()])
    else:
        items.append(str(val).strip())

    seen = set()
    result = []
    for it in items:
        clean = it.strip('"\' ')
        if clean and clean not in seen:
            seen.add(clean)
            result.append(clean)
    return result

@contextmanager
def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        cursor = conn.cursor()
        
        # Audio Files
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS audio_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                format TEXT NOT NULL,
                duration REAL DEFAULT 0,
                size INTEGER DEFAULT 0,
                category TEXT DEFAULT 'biasa', -- 'biasa' | 'darurat'
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Schedules
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                audio_file_id INTEGER NOT NULL,
                schedule_type TEXT NOT NULL DEFAULT 'daily', -- daily, weekdays, interval, once
                time_str TEXT NOT NULL,                      -- HH:MM format
                once_date TEXT,
                days_of_week TEXT DEFAULT 'mon,tue,wed,thu,fri',
                interval_hours INTEGER DEFAULT 2,
                target_multicast INTEGER DEFAULT 1,
                target_local INTEGER DEFAULT 1,
                target_mode TEXT DEFAULT 'all',              -- all, zone, custom
                target_zone TEXT DEFAULT '',
                target_speakers TEXT DEFAULT '',             -- comma-separated IDs
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (audio_file_id) REFERENCES audio_files(id) ON DELETE CASCADE
            )
        """)

        # Speakers Table (Clean & Minimal: Name, IP, Port, Status & Telemetry)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS speakers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                ip_address TEXT NOT NULL UNIQUE,
                port INTEGER DEFAULT 5004,
                zone TEXT DEFAULT '',
                status TEXT DEFAULT 'unknown',      -- 'online', 'offline', 'unknown'
                latency_ms INTEGER DEFAULT 0,
                last_online TIMESTAMP,
                last_checked TIMESTAMP,
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Settings
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        # Audit Logs
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                level TEXT DEFAULT 'INFO',
                event TEXT NOT NULL,
                details TEXT
            )
        """)

        # Default Settings
        defaults = {
            "multicast_ip": "239.255.0.1",
            "multicast_port": "5004",
            "enable_multicast": "true",
            "enable_local": "false",
            "local_volume": "100",
            "audio_codec": "g722",
            "siren_audio_filename": "sirine_ews_test.wav",
            "k3_audio_filename": "safety_k3_chime.wav"
        }
        for k, v in defaults.items():
            cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

        # Migrations for schedules table
        sched_cols = [c[1] for c in cursor.execute("PRAGMA table_info(schedules)").fetchall()]
        if "once_date" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN once_date TEXT")
            cursor.execute("UPDATE schedules SET enabled = 0 WHERE schedule_type = 'once'")
        if "target_mode" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN target_mode TEXT DEFAULT 'all'")
        if "target_zone" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN target_zone TEXT DEFAULT ''")
        if "target_group" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN target_group TEXT DEFAULT ''")
        cursor.execute("""
            UPDATE schedules 
            SET target_group = target_zone 
            WHERE (target_group IS NULL OR target_group = '') AND target_zone IS NOT NULL AND target_zone != ''
        """)
        if "target_speaker_id" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN target_speaker_id INTEGER DEFAULT 0")
        if "target_speakers" not in sched_cols:
            cursor.execute("ALTER TABLE schedules ADD COLUMN target_speakers TEXT DEFAULT ''")

        # Migrations for audio_files table
        audio_cols = [c[1] for c in cursor.execute("PRAGMA table_info(audio_files)").fetchall()]
        if "category" not in audio_cols:
            cursor.execute("ALTER TABLE audio_files ADD COLUMN category TEXT DEFAULT 'biasa'")
        
        # Migrations for speakers table (Auto-discovery & Node Client Support)
        speaker_cols = [c[1] for c in cursor.execute("PRAGMA table_info(speakers)").fetchall()]
        if "node_id" not in speaker_cols:
            cursor.execute("ALTER TABLE speakers ADD COLUMN node_id TEXT")
        if "device_type" not in speaker_cols:
            cursor.execute("ALTER TABLE speakers ADD COLUMN device_type TEXT DEFAULT 'physical'")
        if "hostname" not in speaker_cols:
            cursor.execute("ALTER TABLE speakers ADD COLUMN hostname TEXT DEFAULT ''")
        if "groups" not in speaker_cols:
            cursor.execute("ALTER TABLE speakers ADD COLUMN groups TEXT DEFAULT '[]'")
        cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_speakers_node_id ON speakers(node_id) WHERE node_id IS NOT NULL")
        cursor.execute("DELETE FROM speakers WHERE device_type = 'node' OR node_id IS NOT NULL OR ip_address LIKE 'pending-%'")

        # Idempotent migration: convert legacy group/zone/hybrid schedules to target_speakers
        legacy_schedules = cursor.execute("""
            SELECT id, name, target_mode, target_group, target_zone, target_speaker_id, target_speakers
            FROM schedules
            WHERE COALESCE(TRIM(target_group), '') != ''
               OR COALESCE(TRIM(target_zone), '') != ''
               OR target_mode IN ('group', 'zone', 'hybrid')
        """).fetchall()
        if legacy_schedules:
            speaker_rows = cursor.execute(
                "SELECT id, zone, groups FROM speakers WHERE enabled = 1 AND ip_address NOT LIKE 'pending-%'"
            ).fetchall()
            speaker_group_map = []
            for sp in speaker_rows:
                sp_groups = [g.lower() for g in _parse_legacy_groups(sp["groups"] or sp["zone"])]
                if sp["zone"] and sp["zone"].strip().lower() not in sp_groups:
                    sp_groups.append(sp["zone"].strip().lower())
                speaker_group_map.append((sp["id"], sp_groups))

            migrated_count = 0
            for sched in legacy_schedules:
                legacy_groups = []
                legacy_groups.extend(_parse_legacy_groups(sched["target_group"]))
                legacy_groups.extend(_parse_legacy_groups(sched["target_zone"]))
                legacy_groups_lower = {g.lower() for g in legacy_groups}

                existing_ids = []
                if sched["target_speaker_id"]:
                    try:
                        existing_ids.append(int(sched["target_speaker_id"]))
                    except (TypeError, ValueError):
                        pass
                if sched["target_speakers"]:
                    for raw_id in str(sched["target_speakers"]).split(","):
                        s_id = raw_id.strip()
                        if s_id.isdigit():
                            existing_ids.append(int(s_id))

                matched_ids = [
                    sp_id for sp_id, sp_groups in speaker_group_map
                    if any(lg in sp_groups for lg in legacy_groups_lower)
                ]
                merged_ids = list(dict.fromkeys(matched_ids + existing_ids))
                target_speakers_str = ", ".join(str(i) for i in merged_ids)
                primary_speaker_id = merged_ids[0] if merged_ids else 0

                cursor.execute("""
                    UPDATE schedules
                    SET target_mode = 'speaker',
                        target_speakers = ?,
                        target_speaker_id = ?,
                        target_group = '',
                        target_zone = ''
                    WHERE id = ?
                """, (target_speakers_str, primary_speaker_id, sched["id"]))
                migrated_count += 1

            cursor.execute(
                "INSERT INTO logs (level, event, details) VALUES (?, ?, ?)",
                (
                    "INFO",
                    "SCHEDULE_MIGRATED",
                    f"Migrasi otomatis {migrated_count} jadwal lama dari target group/zone ke daftar speaker spesifik."
                )
            )

        # Ensure siren / ews files are tagged as 'darurat'
        cursor.execute("""
            UPDATE audio_files 
            SET category = 'darurat' 
            WHERE category IS NULL 
               OR category = '' 
               OR LOWER(filename) LIKE '%siren%' 
               OR LOWER(filename) LIKE '%sirine%' 
               OR LOWER(filename) LIKE '%ews%'
               OR LOWER(filename) LIKE '%emergency%'
               OR LOWER(filename) LIKE '%bahaya%'
               OR LOWER(filename) LIKE '%evakuasi%'
        """)

        # Ensure safety / K3 files are tagged as 'safety'
        cursor.execute("""
            UPDATE audio_files 
            SET category = 'safety' 
            WHERE category != 'darurat' AND (
                LOWER(filename) LIKE '%safety%'
                OR LOWER(filename) LIKE '%k3%'
                OR LOWER(filename) LIKE '%keselamatan%'
                OR LOWER(filename) LIKE '%apd%'
                OR LOWER(filename) LIKE '%pelindung%'
                OR LOWER(filename) LIKE '%briefing%'
                OR LOWER(display_name) LIKE '%safety%'
                OR LOWER(display_name) LIKE '%k3%'
                OR LOWER(display_name) LIKE '%keselamatan%'
            )
        """)

        # Pastikan tidak ada path Windows absolut yang tertinggal dari migrasi database
        cursor.execute("""
            UPDATE audio_files 
            SET file_path = filename 
            WHERE file_path LIKE 'C:%' OR file_path LIKE 'D:%' OR file_path LIKE '%\\%'
        """)

        conn.commit()

    # Pre-seed default speakers if table is empty
    seed_default_speakers()

def seed_default_speakers():
    """Tabel speaker dibiarkan bersih agar pengguna mendaftarkan IP speaker mandiri via Web Dashboard."""
    pass

def log_event(event: str, details: str = "", level: str = "INFO"):
    with get_db() as conn:
        conn.execute(
            "INSERT INTO logs (level, event, details) VALUES (?, ?, ?)",
            (level, event, details)
        )
        conn.commit()

def get_settings() -> Dict[str, str]:
    with get_db() as conn:
        return dict(conn.execute("SELECT key, value FROM settings").fetchall())

def update_settings(settings_dict: Dict[str, str]):
    with get_db() as conn:
        for k, v in settings_dict.items():
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
        conn.commit()

def get_all_speakers() -> List[Dict[str, Any]]:
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM speakers ORDER BY name ASC").fetchall()
        return [dict(r) for r in rows]

def get_speaker_by_id(speaker_id: int) -> Optional[Dict[str, Any]]:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM speakers WHERE id = ?", (speaker_id,)).fetchone()
        return dict(row) if row else None

def create_speaker(name: str, ip_address: str, port: int = 5004) -> int:
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO speakers (name, ip_address, port, status)
            VALUES (?, ?, ?, 'unknown')
        """, (name, ip_address, port))
        conn.commit()
        return cursor.lastrowid

def update_speaker(
    speaker_id: int,
    name: str,
    ip_address: str,
    port: int,
    enabled: int = 1,
    reset_status: bool = False
):
    with get_db() as conn:
        cursor = conn.cursor()
        if reset_status:
            cursor.execute("""
                UPDATE speakers 
                SET name = ?, ip_address = ?, port = ?, enabled = ?,
                    status = 'unknown', latency_ms = 0, last_checked = NULL
                WHERE id = ?
            """, (name, ip_address, port, enabled, speaker_id))
        else:
            cursor.execute("""
                UPDATE speakers 
                SET name = ?, ip_address = ?, port = ?, enabled = ?
                WHERE id = ?
            """, (name, ip_address, port, enabled, speaker_id))
        conn.commit()

def delete_speaker(speaker_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM speakers WHERE id = ?", (speaker_id,))
        conn.commit()

def update_speaker_status(speaker_id: int, status: str, latency_ms: int = 0):
    with get_db() as conn:
        now = datetime.now().isoformat()
        if status == "online":
            conn.execute("""
                UPDATE speakers 
                SET status = ?, latency_ms = ?, last_online = ?, last_checked = ? 
                WHERE id = ?
            """, (status, latency_ms, now, now, speaker_id))
        else:
            conn.execute("""
                UPDATE speakers 
                SET status = ?, latency_ms = 0, last_checked = ? 
                WHERE id = ?
            """, (status, now, speaker_id))
        conn.commit()
