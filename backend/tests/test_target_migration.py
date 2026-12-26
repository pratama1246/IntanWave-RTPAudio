import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import database, scheduler


class TargetMigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.audio_dir = Path(self.tmpdir.name) / "audio"
        self.audio_dir.mkdir()
        self.audio_file = self.audio_dir / "bell.wav"
        self.audio_file.write_bytes(b"RIFF")

        self.enterContext(patch.object(database, "DB_PATH", self.db_path))
        self.enterContext(patch.object(scheduler, "AUDIO_DIR", self.audio_dir))

    def _seed_legacy_db(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.executescript("""
            CREATE TABLE audio_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                format TEXT NOT NULL,
                duration REAL DEFAULT 0,
                size INTEGER DEFAULT 0,
                category TEXT DEFAULT 'biasa',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE speakers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                ip_address TEXT NOT NULL UNIQUE,
                port INTEGER DEFAULT 5004,
                zone TEXT DEFAULT 'Dermaga',
                groups TEXT DEFAULT '[]',
                status TEXT DEFAULT 'unknown',
                latency_ms INTEGER DEFAULT 0,
                last_online TIMESTAMP,
                last_checked TIMESTAMP,
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                audio_file_id INTEGER NOT NULL,
                schedule_type TEXT NOT NULL DEFAULT 'daily',
                time_str TEXT NOT NULL,
                once_date TEXT,
                days_of_week TEXT DEFAULT 'mon,tue,wed,thu,fri',
                interval_hours INTEGER DEFAULT 2,
                target_multicast INTEGER DEFAULT 1,
                target_local INTEGER DEFAULT 1,
                target_mode TEXT DEFAULT 'all',
                target_zone TEXT DEFAULT '',
                target_group TEXT DEFAULT '',
                target_speaker_id INTEGER DEFAULT 0,
                target_speakers TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT DEFAULT ''
            );
            CREATE TABLE zones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT DEFAULT ''
            );
        """)
        conn.execute(
            "INSERT INTO audio_files (filename, display_name, file_path, format, duration) VALUES (?, ?, ?, ?, ?)",
            ("bell.wav", "Bel", "bell.wav", "wav", 5.0),
        )
        conn.execute(
            "INSERT INTO speakers (name, ip_address, port, zone, groups, enabled) VALUES (?, ?, ?, ?, ?, 1)",
            ("Spk Dermaga 1", "192.0.2.10", 5004, "Dermaga MP 1", json.dumps(["Dermaga MP 1"])),
        )
        conn.execute(
            "INSERT INTO speakers (name, ip_address, port, zone, groups, enabled) VALUES (?, ?, ?, ?, ?, 1)",
            ("Spk Dermaga 2", "192.0.2.11", 5004, "Dermaga MP 1", json.dumps(["Dermaga MP 1", "Wijayapura"])),
        )
        conn.execute(
            "INSERT INTO speakers (name, ip_address, port, zone, groups, enabled) VALUES (?, ?, ?, ?, ?, 1)",
            ("Spk Kantor", "192.0.2.12", 5004, "Kantor", "[]"),
        )
        conn.execute(
            "INSERT INTO schedules (name, audio_file_id, time_str, target_mode, target_group, target_zone) VALUES (?, 1, '08:00', 'group', 'Dermaga MP 1', '')",
            ("Group Schedule",),
        )
        conn.execute(
            "INSERT INTO schedules (name, audio_file_id, time_str, target_mode, target_group, target_zone) VALUES (?, 1, '09:00', 'zone', '', 'Kantor')",
            ("Zone Schedule",),
        )
        conn.execute(
            "INSERT INTO schedules (name, audio_file_id, time_str, target_mode, target_group, target_speaker_id, target_speakers) VALUES (?, 1, '10:00', 'hybrid', 'Dermaga MP 1', 2, '2, 3')",
            ("Hybrid Schedule",),
        )
        conn.execute(
            "INSERT INTO schedules (name, audio_file_id, time_str, target_mode) VALUES (?, 1, '11:00', 'all')",
            ("All Schedule",),
        )
        conn.execute(
            "INSERT INTO schedules (name, audio_file_id, time_str, target_mode, target_group) VALUES (?, 1, '12:00', 'group', 'Zona Hantu')",
            ("Unmatched Group Schedule",),
        )
        conn.commit()
        conn.close()

    def test_init_db_migrates_legacy_group_zone_and_hybrid_schedules(self):
        self._seed_legacy_db()

        database.init_db()
        database.init_db()  # verify idempotency

        with database.get_db() as conn:
            rows = {
                r["name"]: dict(r)
                for r in conn.execute("SELECT * FROM schedules").fetchall()
            }
            migration_logs = conn.execute(
                "SELECT * FROM logs WHERE event = 'SCHEDULE_MIGRATED'"
            ).fetchall()

        self.assertEqual(rows["Group Schedule"]["target_mode"], "speaker")
        self.assertEqual(rows["Group Schedule"]["target_speakers"], "1, 2")
        self.assertEqual(rows["Group Schedule"]["target_speaker_id"], 1)
        self.assertEqual(rows["Group Schedule"]["target_group"], "")
        self.assertEqual(rows["Group Schedule"]["target_zone"], "")

        self.assertEqual(rows["Zone Schedule"]["target_mode"], "speaker")
        self.assertEqual(rows["Zone Schedule"]["target_speakers"], "3")
        self.assertEqual(rows["Zone Schedule"]["target_speaker_id"], 3)
        self.assertEqual(rows["Zone Schedule"]["target_group"], "")
        self.assertEqual(rows["Zone Schedule"]["target_zone"], "")

        self.assertEqual(rows["Hybrid Schedule"]["target_mode"], "speaker")
        self.assertEqual(rows["Hybrid Schedule"]["target_speakers"], "1, 2, 3")
        self.assertEqual(rows["Hybrid Schedule"]["target_speaker_id"], 1)
        self.assertEqual(rows["Hybrid Schedule"]["target_group"], "")
        self.assertEqual(rows["Hybrid Schedule"]["target_zone"], "")

        self.assertEqual(rows["All Schedule"]["target_mode"], "all")
        self.assertEqual(rows["All Schedule"]["target_speakers"], "")

        self.assertEqual(rows["Unmatched Group Schedule"]["target_mode"], "speaker")
        self.assertEqual(rows["Unmatched Group Schedule"]["target_speakers"], "")
        self.assertEqual(rows["Unmatched Group Schedule"]["target_speaker_id"], 0)
        self.assertEqual(rows["Unmatched Group Schedule"]["target_group"], "")

        self.assertEqual(len(migration_logs), 1)

    def test_scheduler_dispatches_all_and_multi_speaker_and_cancels_empty_target(self):
        self._seed_legacy_db()
        database.init_db()

        settings = {"multicast_ip": "239.255.0.1", "multicast_port": "5004"}
        with patch("app.scheduler.get_settings", return_value=settings), \
             patch.object(scheduler.audio_engine, "play") as mock_play:
            scheduler.trigger_schedule_job(4, force=True)  # All Schedule
            self.assertEqual(mock_play.call_count, 1)
            all_kwargs = mock_play.call_args.kwargs
            self.assertEqual(
                all_kwargs["target_endpoints"],
                ["192.0.2.10:5004", "192.0.2.11:5004", "192.0.2.12:5004", "239.255.0.1:5004"],
            )
            self.assertTrue(all_kwargs["enable_multicast"])

            mock_play.reset_mock()
            scheduler.trigger_schedule_job(1, force=True)  # Migrated Group Schedule -> speakers 1, 2
            self.assertEqual(mock_play.call_count, 1)
            spk_kwargs = mock_play.call_args.kwargs
            self.assertEqual(spk_kwargs["target_endpoints"], ["192.0.2.10:5004", "192.0.2.11:5004"])
            self.assertFalse(spk_kwargs["enable_multicast"])
            self.assertEqual(spk_kwargs["target_desc"], "2 Speaker")

            mock_play.reset_mock()
            scheduler.trigger_schedule_job(5, force=True)  # Unmatched Group -> empty speaker target
            mock_play.assert_not_called()

        with database.get_db() as conn:
            warnings = conn.execute(
                "SELECT details FROM logs WHERE event = 'SCHEDULE_WARNING'"
            ).fetchall()
        self.assertEqual(len(warnings), 1)

    def test_speaker_crud_without_groups(self):
        database.init_db()
        spk_id = database.create_speaker("Horn Utara", "192.0.2.50", 5004)
        spk = database.get_speaker_by_id(spk_id)
        self.assertIsNotNone(spk)
        self.assertEqual(spk["name"], "Horn Utara")
        self.assertEqual(spk["ip_address"], "192.0.2.50")

        database.update_speaker(spk_id, "Horn Selatan", "192.0.2.51", 5006, enabled=0)
        updated = database.get_speaker_by_id(spk_id)
        self.assertEqual(updated["name"], "Horn Selatan")
        self.assertEqual(updated["ip_address"], "192.0.2.51")
        self.assertEqual(updated["port"], 5006)
        self.assertEqual(updated["enabled"], 0)
        self.assertEqual(len(database.get_all_speakers()), 1)
