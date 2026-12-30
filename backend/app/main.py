import asyncio
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from datetime import datetime
from typing import List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, WebSocket, WebSocketDisconnect, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.config import AUDIO_DIR, BASE_DIR, DEFAULT_MULTICAST_IP, DEFAULT_MULTICAST_PORT
from app.database import (
    init_db, get_db, log_event, get_settings, update_settings,
    get_all_speakers, get_speaker_by_id, create_speaker, update_speaker,
    delete_speaker, update_speaker_status,
)
from app.audio_engine import audio_engine, resolve_audio_category
from app.audio_codecs import CODECS
from app.scheduler import (
    JAKARTA_TZ, PREWARM_OFFSET, once_fire_time, reload_schedules, scheduler, trigger_schedule_job,
)
from app.ping_service import ping_ip, scan_all_speakers_parallel, ping_monitor

FRONTEND_DIST = Path(os.getenv("FRONTEND_DIST", str(BASE_DIR.parent / "frontend" / "dist")))


# Websocket connection manager
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        # Kirim status awal playback
        await websocket.send_json(audio_engine.get_status())
        # Kirim status awal seluruh speaker
        try:
            speakers = get_all_speakers()
            await websocket.send_json({"type": "speakers_update", "speakers": speakers})
        except Exception:
            pass

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, data: dict):
        async def _safe_send(conn: WebSocket):
            try:
                await asyncio.wait_for(conn.send_json(data), timeout=0.8)
            except Exception:
                self.disconnect(conn)

        if self.active_connections:
            await asyncio.gather(*[_safe_send(c) for c in list(self.active_connections)])

manager = ConnectionManager()
loop = None

def on_engine_update(status_dict: dict):
    if loop and loop.is_running():
        asyncio.run_coroutine_threadsafe(manager.broadcast(status_dict), loop)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global loop
    loop = asyncio.get_running_loop()
    
    # 1. Init DB
    init_db()
    
    # 2. Sync audio files in storage/audio
    sync_audio_files_to_db()

    # 3. Register audio engine listener
    audio_engine.add_listener(on_engine_update)

    # 4. Start scheduler
    scheduler.start()
    reload_schedules()

    # 5. Start background ping monitor (scan setiap 30 detik)
    ping_monitor.start(broadcast_callback=manager.broadcast, interval_seconds=30)
    
    log_event("SERVER_START", "Server PA Audio Console berhasil dijalankan.")

    yield

    # Shutdown
    ping_monitor.stop()
    scheduler.shutdown()
    audio_engine.stop()
    log_event("SERVER_SHUTDOWN", "Server PA Audio dihentikan.")

app = FastAPI(title="GoPA Audio System", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)

ALLOWED_AUDIO_EXTENSIONS = {".wav", ".mp3", ".ogg", ".flac", ".m4a", ".aac"}
MAX_AUDIO_UPLOAD_BYTES = 50 * 1024 * 1024


def resolve_audio_file(filename: str, fallback_path: Optional[str] = None) -> Path:
    r"""
    Mengembalikan Path file audio yang valid secara portabel lintas OS & Docker container.
    Menolak path traversal, backslash Windows, drive letter, maupun ekstensi di luar allowlist.
    """
    raw = (filename or "").strip()
    if not raw or raw.startswith(".") or "/" in raw or "\\" in raw or ":" in raw or ".." in raw:
        raise ValueError("Invalid audio filename")
    clean_name = Path(raw).name.strip()
    if clean_name != raw or Path(clean_name).suffix.lower() not in ALLOWED_AUDIO_EXTENSIONS:
        raise ValueError("Invalid audio filename")

    base_dir = AUDIO_DIR.resolve()
    fpath = (base_dir / clean_name).resolve()
    if fpath.parent != base_dir:
        raise ValueError("Invalid audio path")
    if fpath.is_file():
        return fpath

    if fallback_path:
        fb_raw = str(fallback_path).strip()
        fb_name = Path(fb_raw.replace("\\", "/")).name.strip()
        if (
            fb_name
            and not fb_name.startswith(".")
            and Path(fb_name).suffix.lower() in ALLOWED_AUDIO_EXTENSIONS
        ):
            alt = (base_dir / fb_name).resolve()
            if alt.parent == base_dir and alt.is_file():
                return alt

    return fpath

def sync_audio_files_to_db():
    """Memindai folder audio dan mendaftarkan file yang belum tercatat atau sinkronisasi path."""
    valid_exts = {".wav", ".mp3", ".ogg", ".flac"}
    with get_db() as conn:
        for f in AUDIO_DIR.glob("*"):
            if f.suffix.lower() in valid_exts and f.is_file():
                existing = conn.execute("SELECT id, category FROM audio_files WHERE filename = ?", (f.name,)).fetchone()
                duration = audio_engine.get_audio_duration(str(f))
                name = f.stem.replace("_", " ").title()
                existing_cat = existing["category"] if existing and "category" in existing.keys() else ""
                cat, _ = resolve_audio_category(existing_cat, f.name, name)

                if not existing:
                    conn.execute("""
                        INSERT INTO audio_files (filename, display_name, file_path, format, duration, size, category)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (f.name, name, str(f.resolve()), f.suffix.lower()[1:], duration, f.stat().st_size, cat))
                else:
                    # Selalu sinkronkan file_path dan size agar sesuai dengan direktori aktif di OS/Container saat ini
                    conn.execute("""
                        UPDATE audio_files 
                        SET file_path = ?, size = ?, duration = CASE WHEN duration <= 0 THEN ? ELSE duration END,
                            category = CASE WHEN category IS NULL OR category = '' OR category = 'biasa' THEN ? ELSE category END
                        WHERE id = ?
                    """, (str(f.resolve()), f.stat().st_size, duration, cat, existing["id"]))
        conn.commit()

# --- WEBSOCKET ---
@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# --- AUDIO LIBRARY ENDPOINTS ---
class AudioUpdateRequest(BaseModel):
    category: Optional[str] = None
    display_name: Optional[str] = None

@app.get("/api/audio")
def list_audio():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM audio_files ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

def sanitize_label(text: Optional[str]) -> str:
    if not text:
        return ""
    return re.sub(r"[`$\r\n]+", " ", str(text)).strip()

@app.post("/api/audio/upload")
async def upload_audio(
    file: UploadFile = File(...), 
    display_name: Optional[str] = Form(None),
    category: Optional[str] = Form("biasa")
):
    raw_name = (file.filename or "").strip()
    safe_filename = Path(raw_name.replace("\\", "/")).name.strip()
    if not safe_filename or safe_filename.startswith(".") or any(c in safe_filename for c in ("/", "\\", ":", "\x00")):
        raise HTTPException(status_code=400, detail="Nama file tidak valid")

    ext = Path(safe_filename).suffix.lower()
    if ext not in ALLOWED_AUDIO_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Format file harus MP3, WAV, OGG, FLAC, M4A, atau AAC")

    base_dir = AUDIO_DIR.resolve()
    save_path = (base_dir / safe_filename).resolve()
    if save_path.parent != base_dir:
        raise HTTPException(status_code=400, detail="Path penyimpanan file tidak valid")

    total_written = 0
    try:
        with open(save_path, "wb") as buffer:
            while True:
                chunk = file.file.read(65536)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > MAX_AUDIO_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="Ukuran file audio melebihi batas 50MB")
                buffer.write(chunk)
    except HTTPException:
        save_path.unlink(missing_ok=True)
        raise

    duration = audio_engine.get_audio_duration(str(save_path))
    raw_disp = display_name if display_name else Path(safe_filename).stem.replace("_", " ").title()
    disp_name = sanitize_label(raw_disp) or Path(safe_filename).stem
    size = save_path.stat().st_size
    cat = (category or "biasa").strip().lower()
    if cat in ("k3", "safety"):
        cat = "safety"
    elif cat not in ("biasa", "darurat", "safety"):
        cat = "biasa"

    with get_db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO audio_files (filename, display_name, file_path, format, duration, size, category)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (safe_filename, disp_name, str(save_path), ext[1:], duration, size, cat))
        conn.commit()

    log_event("AUDIO_UPLOADED", f"Berhasil mengunggah '{disp_name}' [{cat.upper()}] ({safe_filename})")
    await manager.broadcast({"type": "audio_update", "audio_list": list_audio()})
    return {"message": "Upload berhasil", "filename": safe_filename, "category": cat}

@app.patch("/api/audio/{audio_id}")
async def update_audio_info(audio_id: int, req: AudioUpdateRequest):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audio_files WHERE id = ?", (audio_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Audio tidak ditemukan")
        
        updates = []
        params = []
        cat = None
        if req.category is not None:
            cat = req.category.strip().lower()
            if cat in ("k3", "safety"):
                cat = "safety"
            if cat in ("biasa", "darurat", "safety"):
                updates.append("category = ?")
                params.append(cat)
        if req.display_name is not None and sanitize_label(req.display_name):
            updates.append("display_name = ?")
            params.append(sanitize_label(req.display_name))
            
        if updates:
            params.append(audio_id)
            conn.execute(f"UPDATE audio_files SET {', '.join(updates)} WHERE id = ?", params)
            conn.commit()
            log_event("AUDIO_UPDATED", f"Memperbarui audio ID {audio_id}: [{cat.upper() if cat else row['category'].upper()}] {sanitize_label(req.display_name) or row['display_name']}")
            
    await manager.broadcast({"type": "audio_update", "audio_list": list_audio()})
    return {"message": "Audio berhasil diperbarui"}

@app.delete("/api/audio/{audio_id}")
async def delete_audio(audio_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audio_files WHERE id = ?", (audio_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Audio tidak ditemukan")

        fpath = resolve_audio_file(row["filename"], row["file_path"])
        if fpath.exists():
            try:
                fpath.unlink()
            except Exception:
                pass

        conn.execute("DELETE FROM audio_files WHERE id = ?", (audio_id,))
        conn.commit()

    log_event("AUDIO_DELETED", f"Menghapus audio: '{row['display_name']}'")
    await manager.broadcast({"type": "audio_update", "audio_list": list_audio()})
    return {"message": "Audio berhasil dihapus"}

@app.get("/api/audio/{audio_id}/stream")
def stream_audio(audio_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM audio_files WHERE id = ?", (audio_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Audio tidak ditemukan")
        fpath = resolve_audio_file(row["filename"], row["file_path"])
        if not fpath.exists():
            raise HTTPException(status_code=404, detail="Berkas fisik tidak ditemukan")
        fmt = row["format"].lower()
        media_type = "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}"
        return FileResponse(str(fpath), media_type=media_type)

@app.get("/api/audio/stream-file/{filename}")
def stream_audio_by_filename(filename: str):
    try:
        fpath = resolve_audio_file(filename)
    except ValueError:
        raise HTTPException(status_code=400, detail="Nama file audio tidak valid")
    if not fpath.exists():
        raise HTTPException(status_code=404, detail="Berkas fisik tidak ditemukan")
    ext = fpath.suffix.lower()[1:]
    media_type = "audio/mpeg" if ext == "mp3" else f"audio/{ext}"
    return FileResponse(str(fpath), media_type=media_type)

# --- PLAYBACK CONTROLS ---
class PlayRequest(BaseModel):
    audio_id: Optional[int] = None
    filename: Optional[str] = None
    enable_multicast: Optional[bool] = None
    enable_local: Optional[bool] = None
    target_mode: Optional[str] = "all"  # 'all' | 'speaker'
    speaker_id: Optional[int] = None
    speaker_ids: Optional[List[int]] = None

@app.post("/api/play")
def play_audio(req: PlayRequest):
    with get_db() as conn:
        if req.audio_id:
            row = conn.execute("SELECT * FROM audio_files WHERE id = ?", (req.audio_id,)).fetchone()
        elif req.filename:
            row = conn.execute("SELECT * FROM audio_files WHERE filename = ?", (req.filename,)).fetchone()
        else:
            raise HTTPException(status_code=400, detail="audio_id atau filename harus disertakan")

    if not row:
        raise HTTPException(status_code=404, detail="File audio tidak ditemukan")

    # Pastikan file audio valid lintas platform (mengatasi path Windows absolut di Linux Docker)
    audio_path = resolve_audio_file(row["filename"], row["file_path"])
    if not audio_path.exists():
        raise HTTPException(status_code=404, detail=f"Berkas fisik audio '{row['filename']}' tidak ditemukan di storage server")

    target_endpoints = None
    target_desc = "Semua Speaker"

    raw_ids = list(req.speaker_ids or [])
    if req.speaker_id and req.speaker_id not in raw_ids:
        raw_ids.append(req.speaker_id)
    target_speaker_ids = list(dict.fromkeys(raw_ids))

    is_all_mode = (req.target_mode == "all" and not target_speaker_ids)

    if not is_all_mode:
        with get_db() as conn:
            all_spk_rows = conn.execute(
                "SELECT id, name, ip_address, port FROM speakers WHERE enabled = 1 AND ip_address NOT LIKE 'pending-%'"
            ).fetchall()
            matching_rows = [r for r in all_spk_rows if r["id"] in target_speaker_ids]

        if matching_rows:
            target_endpoints = [f"{r['ip_address']}:{r['port']}" for r in matching_rows]
            if len(matching_rows) == 1:
                target_desc = f"Speaker {matching_rows[0]['name']}"
            else:
                target_desc = f"{len(matching_rows)} Speaker"
        else:
            raise HTTPException(
                status_code=404,
                detail="Speaker target tidak ditemukan atau sedang nonaktif"
            )

    if is_all_mode:
        # Mode "all" (Semua Speaker): Kirim ke seluruh IP speaker fisik terdaftar + Multicast
        with get_db() as conn:
            rows = conn.execute("SELECT ip_address, port FROM speakers WHERE enabled = 1 AND ip_address NOT LIKE 'pending-%'").fetchall()
            settings = get_settings()
            mc_ip = settings.get("multicast_ip", DEFAULT_MULTICAST_IP)
            mc_port = settings.get("multicast_port", str(DEFAULT_MULTICAST_PORT))
            target_endpoints = [f"{r['ip_address']}:{r['port']}" for r in rows]
            target_endpoints.append(f"{mc_ip}:{mc_port}")
            target_desc = f"Semua Speaker ({len(rows)} Speaker & Multicast)"

    try:
        cat = row["category"] if "category" in row.keys() else "biasa"
        audio_engine.play(
            file_path=str(audio_path.resolve()),
            title=row["display_name"],
            enable_multicast=req.enable_multicast,
            enable_local=req.enable_local,
            target_endpoints=target_endpoints,
            target_desc=target_desc,
            category=cat,
            is_manual=True
        )
        return {"message": "Siaran dimulai", "status": audio_engine.get_status()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/stop")
def stop_audio():
    audio_engine.stop()
    return {"message": "Siaran dihentikan", "status": audio_engine.get_status()}

@app.get("/api/playback")
def get_playback_status():
    return audio_engine.get_status()

@app.get("/api/playback/sessions")
def get_playback_sessions():
    return audio_engine.get_status().get("active_sessions", [])

@app.post("/api/playback/sessions/{session_id}/stop")
def stop_playback_session(session_id: str):
    success = audio_engine.stop_session(session_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Sesi '{session_id}' tidak ditemukan")
    return {"message": f"Sesi {session_id} dihentikan", "status": audio_engine.get_status()}

@app.get("/api/playback/queue")
def get_playback_queue():
    return audio_engine.get_status().get("queue", [])

@app.delete("/api/playback/queue/{queue_id}")
def delete_playback_queue_item(queue_id: str):
    success = audio_engine.remove_queued_item(queue_id)
    if not success:
        raise HTTPException(status_code=404, detail=f"Item antrean '{queue_id}' tidak ditemukan")
    return {"message": f"Item antrean {queue_id} dihapus", "status": audio_engine.get_status()}

# --- SPEAKERS MONITORING & CRUD ---
def validate_ip_address(ip_str: str, *, allow_pending: bool = False) -> str:
    raw = (ip_str or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Alamat IP tidak boleh kosong")
    if allow_pending and raw.startswith("pending-") and re.fullmatch(r"pending-[A-Za-z0-9_.-]+", raw):
        return raw
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Format IP Address tidak valid: '{raw}'")

def validate_speaker_ip(ip_str: str) -> str:
    return validate_ip_address(ip_str, allow_pending=True)

def validate_speaker_port(port: int) -> int:
    try:
        p = int(port)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Port harus berupa angka (1-65535)")
    if not (1 <= p <= 65535):
        raise HTTPException(status_code=400, detail="Port harus berada di rentang 1-65535")
    return p

class SpeakerCreate(BaseModel):
    name: str
    ip_address: str
    port: int = 5004

class SpeakerUpdate(BaseModel):
    name: str
    ip_address: str
    port: int = 5004
    enabled: Optional[int] = None

@app.get("/api/speakers")
def list_speakers():
    return get_all_speakers()

@app.post("/api/speakers")
async def add_speaker(s: SpeakerCreate):
    safe_ip = validate_speaker_ip(s.ip_address)
    safe_port = validate_speaker_port(s.port)
    safe_name = sanitize_label(s.name) or "Speaker"
    try:
        new_id = create_speaker(safe_name, safe_ip, safe_port)
        log_event("SPEAKER_ADDED", f"Menambah speaker '{safe_name}' ({safe_ip})")
        await manager.broadcast({"type": "speakers_update", "speakers": get_all_speakers()})
        return {"message": "Speaker berhasil ditambahkan", "id": new_id}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"IP Address '{safe_ip}' sudah digunakan oleh speaker lain")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Gagal menambah speaker: {e}")

@app.put("/api/speakers/{speaker_id}")
async def edit_speaker(speaker_id: int, s: SpeakerUpdate):
    existing = get_speaker_by_id(speaker_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Speaker tidak ditemukan")
    safe_ip = validate_speaker_ip(s.ip_address)
    safe_port = validate_speaker_port(s.port)
    safe_name = sanitize_label(s.name) or existing["name"]
    enabled = existing["enabled"] if s.enabled is None else s.enabled
    ip_changed = safe_ip != existing["ip_address"]
    try:
        update_speaker(speaker_id, safe_name, safe_ip, safe_port, enabled=enabled, reset_status=ip_changed)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"IP Address '{safe_ip}' sudah digunakan oleh speaker lain")
    log_event("SPEAKER_UPDATED", f"Memperbarui speaker '{safe_name}' ({safe_ip})")
    await manager.broadcast({"type": "speakers_update", "speakers": get_all_speakers()})
    return {"message": "Speaker berhasil diperbarui"}

@app.delete("/api/speakers/{speaker_id}")
async def remove_speaker(speaker_id: int):
    existing = get_speaker_by_id(speaker_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Speaker tidak ditemukan")
    delete_speaker(speaker_id)
    log_event("SPEAKER_DELETED", f"Menghapus speaker '{existing['name']}' ({existing['ip_address']})")
    await manager.broadcast({"type": "speakers_update", "speakers": get_all_speakers()})
    return {"message": "Speaker berhasil dihapus"}

@app.post("/api/speakers/{speaker_id}/ping")
async def ping_single_speaker(speaker_id: int):
    sp = get_speaker_by_id(speaker_id)
    if not sp:
        raise HTTPException(status_code=404, detail="Speaker tidak ditemukan")

    is_online, latency = await ping_ip(sp["ip_address"])
    status = "online" if is_online else "offline"

    update_speaker_status(speaker_id, status, latency)
    updated = get_speaker_by_id(speaker_id)
    await manager.broadcast({"type": "speakers_update", "speakers": get_all_speakers()})
    return {"online": is_online, "latency_ms": latency, "speaker": updated}

@app.post("/api/speakers/scan")
async def scan_all_speakers():
    updated_speakers = await scan_all_speakers_parallel()
    await manager.broadcast({"type": "speakers_update", "speakers": updated_speakers})
    return {"message": "Pemindaian selesai", "speakers": updated_speakers}

@app.post("/api/speakers/{speaker_id}/test-audio")
def test_speaker_audio_endpoint(speaker_id: int):
    sp = get_speaker_by_id(speaker_id)
    if not sp:
        raise HTTPException(status_code=404, detail="Speaker tidak ditemukan")
    try:
        audio_engine.test_speaker_audio(sp["ip_address"], sp["port"])
        return {"message": f"Uji suara dikirim ke {sp['name']} ({sp['ip_address']})"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# --- SCHEDULES ---
class ScheduleCreate(BaseModel):
    name: str
    audio_file_id: int
    schedule_type: str = "daily"
    time_str: str
    once_date: Optional[str] = None
    days_of_week: Optional[str] = "mon,tue,wed,thu,fri"
    interval_hours: Optional[int] = 2
    target_multicast: bool = True
    target_local: bool = False
    target_mode: Optional[str] = "all"
    target_speaker_id: Optional[int] = 0
    target_speakers: Optional[str] = ""
    enabled: bool = True

@app.get("/api/schedules")
def list_schedules():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT s.*, a.display_name as audio_title 
            FROM schedules s
            LEFT JOIN audio_files a ON s.audio_file_id = a.id
            ORDER BY s.time_str ASC
        """).fetchall()
        return [dict(r) for r in rows]

def normalize_time_str(time_str: str) -> str:
    """Membersihkan, mendeduplikasi, dan mengurutkan secara kronologis multi-jam (misal '15:00, 08:00' -> '08:00, 15:00')."""
    if not time_str:
        return "08:00"
    times = set()
    for t in time_str.split(","):
        t_clean = t.strip()
        if ":" in t_clean:
            parts = t_clean.split(":")
            try:
                h = int(parts[0])
                m = int(parts[1])
                if 0 <= h <= 23 and 0 <= m <= 59:
                    times.add(f"{h:02d}:{m:02d}")
            except Exception:
                pass
    if not times:
        return "08:00"
    return ", ".join(sorted(list(times)))

def validate_once_date(once_date: Optional[str], time_str: str) -> str:
    try:
        if not once_date:
            raise ValueError
        fire_time = once_fire_time(once_date, time_str)
    except ValueError:
        raise HTTPException(status_code=422, detail="Sekali siar membutuhkan satu tanggal dan satu jam WIB.")
    if fire_time - PREWARM_OFFSET <= datetime.now(JAKARTA_TZ):
        raise HTTPException(status_code=422, detail="Pilih waktu Sekali siar yang masih akan datang.")
    return fire_time.date().isoformat()


@app.post("/api/schedules")
async def create_schedule(s: ScheduleCreate):
    has_speakers = bool((s.target_speakers or "").strip() or s.target_speaker_id)
    norm_mode = "speaker" if has_speakers else "all"
    norm_time = normalize_time_str(s.time_str)
    once_date = validate_once_date(s.once_date, norm_time) if s.schedule_type == "once" else None
    with get_db() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO schedules (name, audio_file_id, schedule_type, time_str, once_date, days_of_week, interval_hours, target_multicast, target_local, target_mode, target_group, target_zone, target_speaker_id, target_speakers, enabled)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '', ?, ?, ?)
        """, (s.name, s.audio_file_id, s.schedule_type, norm_time, once_date, s.days_of_week, s.interval_hours, int(s.target_multicast), int(s.target_local), norm_mode, s.target_speaker_id or 0, s.target_speakers or "", int(s.enabled)))
        conn.commit()

    reload_schedules()
    log_event("SCHEDULE_CREATED", f"Membuat jadwal baru: '{s.name}' pada {norm_time}")
    await manager.broadcast({"type": "schedules_update", "schedules": list_schedules()})
    return {"message": "Jadwal berhasil dibuat"}

@app.put("/api/schedules/{schedule_id}")
async def update_schedule(schedule_id: int, s: ScheduleCreate):
    has_speakers = bool((s.target_speakers or "").strip() or s.target_speaker_id)
    norm_mode = "speaker" if has_speakers else "all"
    norm_time = normalize_time_str(s.time_str)
    once_date = validate_once_date(s.once_date, norm_time) if s.schedule_type == "once" else None
    with get_db() as conn:
        conn.execute("""
            UPDATE schedules 
            SET name = ?, audio_file_id = ?, schedule_type = ?, time_str = ?, once_date = ?,
                days_of_week = ?, interval_hours = ?, target_multicast = ?, target_local = ?,
                target_mode = ?, target_group = '', target_zone = '', target_speaker_id = ?, target_speakers = ?
            WHERE id = ?
        """, (s.name, s.audio_file_id, s.schedule_type, norm_time, once_date, s.days_of_week, s.interval_hours, int(s.target_multicast), int(s.target_local), norm_mode, s.target_speaker_id or 0, s.target_speakers or "", schedule_id))
        conn.commit()

    reload_schedules()
    log_event("SCHEDULE_UPDATED", f"Memperbarui jadwal: '{s.name}' pada {norm_time}")
    await manager.broadcast({"type": "schedules_update", "schedules": list_schedules()})
    return {"message": "Jadwal berhasil diperbarui"}

@app.patch("/api/schedules/{schedule_id}/toggle")
async def toggle_schedule(schedule_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT enabled, name, schedule_type, once_date, time_str FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Jadwal tidak ditemukan")

        new_val = 0 if row["enabled"] else 1
        if new_val and row["schedule_type"] == "once":
            validate_once_date(row["once_date"], row["time_str"])
        conn.execute("UPDATE schedules SET enabled = ? WHERE id = ?", (new_val, schedule_id))
        conn.commit()

    reload_schedules()
    log_event("SCHEDULE_TOGGLE", f"Mengubah status jadwal '{row['name']}' menjadi {'AKTIF' if new_val else 'NONAKTIF'}")
    await manager.broadcast({"type": "schedules_update", "schedules": list_schedules()})
    return {"message": "Status jadwal diperbarui", "enabled": bool(new_val)}

@app.delete("/api/schedules/{schedule_id}")
async def delete_schedule(schedule_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        conn.commit()

    reload_schedules()
    log_event("SCHEDULE_DELETED", f"Menghapus jadwal id {schedule_id}")
    await manager.broadcast({"type": "schedules_update", "schedules": list_schedules()})
    return {"message": "Jadwal berhasil dihapus"}

_last_manual_triggers = {}

@app.post("/api/schedules/{schedule_id}/trigger")
def trigger_schedule_manually(schedule_id: int):
    """Meminta pemutaran jadwal sesuai target dan antrean playback."""
    now = time.time()
    if _last_manual_triggers.get(schedule_id) and (now - _last_manual_triggers[schedule_id] < 1.5):
        return {"message": "Permintaan beruntun diabaikan (anti dobel-klik)", "status": "debounced"}
    _last_manual_triggers[schedule_id] = now

    with get_db() as conn:
        row = conn.execute("SELECT id, name FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Jadwal tidak ditemukan")

    threading.Thread(target=trigger_schedule_job, args=[schedule_id, True], daemon=True).start()
    log_event("SCHEDULE_MANUAL_TRIGGER", f"Memicu siaran jadwal secara manual: '{row['name']}'")
    return {"message": f"Permintaan pemutaran jadwal '{row['name']}' diterima"}

# --- HEALTH, SETTINGS & LOGS ---
@app.get("/api/health")
def health_check():
    return {"status": "ok", "service": "IntanWave Audio Server"}

@app.get("/api/settings")
def read_settings():
    return get_settings()

@app.put("/api/settings")
def save_settings(payload: dict):
    if "audio_codec" in payload and (not isinstance(payload["audio_codec"], str) or payload["audio_codec"] not in CODECS):
        raise HTTPException(status_code=422, detail="Codec audio tidak didukung")
    if "multicast_ip" in payload:
        payload["multicast_ip"] = validate_ip_address(str(payload["multicast_ip"] or ""), allow_pending=False)
    if "multicast_port" in payload:
        payload["multicast_port"] = str(validate_speaker_port(payload["multicast_port"]))
    update_settings(payload)
    return {"message": "Pengaturan disimpan", "settings": get_settings()}

@app.get("/api/time")
def get_server_time():
    now = datetime.now()
    return {
        "time": now.strftime("%H:%M:%S"),
        "date": now.strftime("%Y-%m-%d"),
        "timestamp": now.timestamp(),
        "timezone": "WIB"
    }

@app.get("/api/logs")
def get_logs():
    with get_db() as conn:
        rows = conn.execute("""
            SELECT id, 
                   COALESCE(datetime(timestamp, 'localtime'), timestamp) AS timestamp, 
                   level, event, details 
            FROM logs 
            ORDER BY id DESC LIMIT 100
        """).fetchall()
        return [dict(r) for r in rows]

# --- STATIC FRONTEND ASSETS ---
if FRONTEND_DIST.exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        dist_root = FRONTEND_DIST.resolve()
        file_path = (FRONTEND_DIST / full_path).resolve()
        if dist_root in file_path.parents and file_path.is_file():
            is_static_asset = "/assets/" in full_path or full_path.endswith((".js", ".css", ".ico", ".png", ".svg", ".woff2"))
            headers = {"Cache-Control": "public, max-age=86400"} if is_static_asset else {"Cache-Control": "no-cache"}
            return FileResponse(file_path, headers=headers)
        return FileResponse(FRONTEND_DIST / "index.html", headers={"Cache-Control": "no-cache"})
