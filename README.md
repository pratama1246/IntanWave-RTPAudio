# IntanWave RTP Audio

<p align="center"><img src="frontend/public/logo.png" width="120" alt="IntanWave logo" /></p>

**LAN-based RTP multicast/unicast audio broadcast server with a React management console, FastAPI backend, SQLite storage, scheduled announcements, and FFmpeg delivery to IP speakers.**

![Docker](https://img.shields.io/badge/Docker-Host_Network-2496ED?logo=docker&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19.3.1-61DAFB?logo=react&logoColor=black)
![pnpm](https://img.shields.io/badge/pnpm-12.18.0-F69220?logo=pnpm&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-Local-003B57?logo=sqlite&logoColor=white)
![Memory Limit](https://img.shields.io/badge/RAM_Limit-150M-555555)
![License](https://img.shields.io/badge/License-MIT-green)

Developed for PT Pelabuhan Indonesia (Persero) Cabang Tanjung Intan as the **web/Python RTP server** (separate from IntanWave Desktop, C#/WinUI 3). Source availability does not establish site acceptance or emergency-system certification. **Contact:** [Pratama Putra](https://github.com/pratama1246) · [Issues](https://github.com/pratama1246/IntanWave-RTPAudio/issues).

---

## Quick Start (Linux Docker)

Test in an isolated host/network first. Startup initializes the scheduler, so an existing `backend/storage/pa_system.db` may contain enabled schedules.

```bash
git clone https://github.com/pratama1246/IntanWave-RTPAudio.git
cd IntanWave-RTPAudio

# Inspect network_mode: host, mounts, and existing schedules first
docker compose up -d --build
docker compose ps

# Health check (does not verify speaker audio playback)
curl -f http://127.0.0.1:7080/api/health
```

Open `http://<server-IP>:7080` from an approved LAN workstation. Note that `deploy-linux.sh` alters Git tracking/filemode for the database and storage permissions before launching Compose; review it before using it in place of the explicit commands above.

---

## Operational Scope & Capabilities

- **Scheduled Announcements (`Asia/Jakarta`):** APScheduler submits timed broadcasts to `audio_engine.py`, which coordinates sessions, target conflicts, priorities, and a routine queue.
- **Speaker Targeting & Legacy Migration:** Supports either **all speakers** (`target_mode: all`) or **selected speakers** (`target_mode: speaker`). On startup, legacy group/zone/hybrid schedules are migrated automatically to `target_speakers` and logged as `SCHEDULE_MIGRATED`; unmatched legacy schedules remain in `speaker` mode with an empty list so they cancel with `SCHEDULE_WARNING` instead of broadcasting globally. Legacy tables/columns are kept intact.
- **Web Console & Live Telemetry:** React 19 UI communicates over FastAPI REST APIs and WebSocket updates. `ping_service.py` tracks speaker ICMP reachability, and SQLite stores settings, schedules, speakers, and audit events (`/api/logs`).
- **Configurable FFmpeg RTP Codec Profiles (`backend/app/audio_codecs.py`):** Active codec is stored as `audio_codec` (default `g722`, mono output). Codec changes apply to subsequent broadcasts only and do not reconfigure physical receivers.

| Profile | Encoder & Audio Rate | RTP Payload | Configured Packet-Size Limit |
| --- | --- | --- | --- |
| G.722 *(default)* | `g722`, 16 kHz | `9` | `172` |
| G.711A / PCMA | `pcm_alaw`, 8 kHz | `8` | `172` |
| G.711U / PCMU | `pcm_mulaw`, 8 kHz | `0` | `172` |
| Opus | `libopus`, 48 kHz, 64 kbit/s | `111` (dynamic) | `1200` |

*G.722 uses an 8 kHz RTP clock despite 16 kHz audio sampling. Opus receivers require matching dynamic payload mapping.*

---

## Known Security Debt & Operational Trade-offs

1. **No Application Authentication Boundary:** The web console and REST/WebSocket endpoints do not enforce login. Restrict port `7080` strictly to an access-controlled operating VLAN/LAN.
2. **Host Networking & Bind-Mounted Code:** `docker-compose.yml` runs with `network_mode: host`, `mem_limit: 150m`, and bind-mounts `./backend/app:/app/backend/app`. Rebuilding the image alone does not replace bind-mounted Python code.
3. **Physical Verification Limits:** RTP transport does not guarantee acoustic synchronization across horn speakers. ICMP ping verifies IP reachability only, and HTTP `200` on `/api/health` does not prove audible output. Do not rely on this server as the sole emergency-broadcast channel.
4. **Unpinned Python Requirements:** `backend/requirements.txt` declares lower bounds (`>=`) only (`fastapi>=0.115.0`, `uvicorn>=0.30.0`, `pydantic>=2.8.0`, `apscheduler>=3.10.0`, `python-multipart>=0.0.9`), not exact lockfile pins.
5. **Host Clock Dependency:** APScheduler uses `Asia/Jakarta`, while `/api/time` labels host local time as WIB. NTP synchronization is managed by the host OS.

---

## System Architecture

```mermaid
flowchart LR
    Browser["React Operator Console"] -->|"REST & WebSocket"| API["FastAPI (:7080)"]
    API --> DB[("SQLite (pa_system.db) & Audio Files")]
    Scheduler["APScheduler (Asia/Jakarta)"] --> Engine["Audio Engine & Priority Queue"]
    API --> Engine
    Engine --> FFmpeg["FFmpeg (RTP Codec Encoder)"]
    FFmpeg --> Speakers["Multicast / Unicast IP Speakers"]
    Engine --> Local["Optional Local ffplay"]
    Ping["Speaker Ping Service"] --> API
```

---

## Repository Structure

```text
IntanWave-RTPAudio/
├── backend/
│   ├── app/
│   │   ├── audio_codecs.py       # Codec profiles and FFmpeg RTP arguments
│   │   ├── audio_engine.py       # Session, target, priority, and process control
│   │   ├── config.py             # Paths and environment defaults
│   │   ├── database.py           # SQLite schema, settings, and audit access
│   │   ├── main.py               # HTTP/WebSocket routes and static frontend serving
│   │   ├── ping_service.py       # ICMP reachability monitoring
│   │   └── scheduler.py          # Asia/Jakarta schedule execution
│   ├── storage/audio/            # Uploaded broadcast audio files and pa_system.db
│   ├── tests/                    # 3 unit test modules (codecs, playback, migration)
│   └── requirements.txt          # Python backend dependencies (lower bounds)
├── frontend/
│   ├── public/logo.png
│   ├── src/                      # React 19 + Tailwind CSS 4 console
│   ├── tests/                    # 4 .cjs tests (countdown, save, toggle, websocket)
│   ├── package.json              # pnpm@12.18.0 manifest
│   └── pnpm-lock.yaml
├── Dockerfile                    # Node 24 build + Python 3.12-slim + FFmpeg runner
├── docker-compose.yml            # Host-network deployment with 150M memory cap
├── deploy-linux.sh               # Convenience script (modifies Git tracking/perms)
├── run_server.py                 # Local launcher listening on 0.0.0.0:7080
└── LICENSE                       # MIT License
```

---

## Configuration & Operations

| Item | Default / Source | Meaning |
| --- | --- | --- |
| `PORT` | `7080` | HTTP dashboard, REST API, and WebSocket port |
| `MULTICAST_IP`, `MULTICAST_PORT` | `239.255.0.1`, `5004` | Environment defaults (active destination is persisted in SQLite) |
| `TZ` | `Asia/Jakarta` | Container timezone for scheduler and logs |
| `FRONTEND_DIST` | `frontend/dist` | Built frontend directory served by FastAPI |
| Database / Audio | `backend/storage/pa_system.db`, `backend/storage/audio` | Persistent state and recordings |
| Resource limit | `mem_limit: 150m` | Configured Compose cap (reservation `64m`) |

**Backup & Safe Stop:** Stop active playback from the console, run `docker compose stop audio-server`, confirm the container stopped, and back up the entire `backend/storage/` directory (including any WAL/SHM sidecars). On the `pelindo-org` server, `create-recovery-snapshot.sh` performs an online SQLite backup (`intanwave.db`) without stopping the service.

**Quick Troubleshooting:**
- *Dashboard down:* check `docker compose ps`, port `7080`, and `docker compose logs --tail=100 audio-server`.
- *Health OK but UI missing:* confirm `frontend/dist` exists and matches `FRONTEND_DIST`.
- *Speaker pings but silent:* verify destination IP/port, matching receiver codec/payload, FFmpeg errors, and multicast VLAN routing.
- *Echo/lag across speakers:* record receiver models, codecs, and network path; escalate to audio/network support.

---

## Local Development, Testing & License

Requires Python 3.12, FFmpeg (plus `ffplay` for local audio output), Node.js 24, and `pnpm@12.18.0`.

```bash
python -m venv .venv
# Linux: source .venv/bin/activate | PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r backend/requirements.txt

cd frontend
pnpm install --frozen-lockfile
pnpm run build
cd ..

# Run server (use a test DB and isolated speaker targets)
python run_server.py
```

**Automated Tests (safe, no physical speaker broadcast):**

```bash
# Backend: 3 unittest modules (loopback RTP receivers)
cd backend && python -m unittest discover -s tests -p "test_*.py" && cd ..

# Frontend: 4 standalone checks
node frontend/tests/countdown.test.cjs
node frontend/tests/schedule-save.test.cjs
node frontend/tests/schedule-toggle.test.cjs
node frontend/tests/websocket-lifecycle.test.cjs
```

Licensed under the [MIT License](LICENSE).
