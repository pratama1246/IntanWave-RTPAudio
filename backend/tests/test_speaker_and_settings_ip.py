import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import database, main


class SpeakerAndSettingsIPTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = Path(self.tmpdir.name) / "test.db"

        self.enterContext(patch.object(database, "DB_PATH", self.db_path))
        database.init_db()
        self.client = TestClient(main.app)

    def _create_speaker(self, name: str, ip_address: str, port: int = 5004, status: str = "online", enabled: int = 1) -> int:
        speaker_id = database.create_speaker(name, ip_address, port)
        with database.get_db() as conn:
            conn.execute(
                "UPDATE speakers SET status = ?, latency_ms = 12, last_checked = '2026-01-01T00:00:00', enabled = ? WHERE id = ?",
                (status, enabled, speaker_id),
            )
            conn.commit()
        return speaker_id

    def test_edit_speaker_updates_ip_resets_status_and_preserves_enabled(self):
        speaker_id = self._create_speaker("Dermaga 1", "192.168.1.10", port=5004, status="online", enabled=0)

        res = self.client.put(
            f"/api/speakers/{speaker_id}",
            json={"name": "Dermaga 1", "ip_address": " 192.168.1.25 ", "port": 5006},
        )
        self.assertEqual(res.status_code, 200, res.text)

        updated = database.get_speaker_by_id(speaker_id)
        self.assertIsNotNone(updated)
        self.assertEqual(updated["ip_address"], "192.168.1.25")
        self.assertEqual(updated["port"], 5006)
        self.assertEqual(updated["status"], "unknown")
        self.assertEqual(updated["latency_ms"], 0)
        self.assertIsNone(updated["last_checked"])
        self.assertEqual(updated["enabled"], 0)

    def test_edit_speaker_duplicate_ip_returns_409(self):
        self._create_speaker("Speaker A", "192.168.1.10")
        speaker_b_id = self._create_speaker("Speaker B", "192.168.1.11")

        res = self.client.put(
            f"/api/speakers/{speaker_b_id}",
            json={"name": "Speaker B", "ip_address": "192.168.1.10", "port": 5004},
        )
        self.assertEqual(res.status_code, 409, res.text)
        self.assertIn("sudah digunakan", res.json()["detail"])

        speaker_b = database.get_speaker_by_id(speaker_b_id)
        self.assertEqual(speaker_b["ip_address"], "192.168.1.11")

    def test_edit_speaker_invalid_ip_returns_400(self):
        speaker_id = self._create_speaker("Speaker A", "192.168.1.10")

        res = self.client.put(
            f"/api/speakers/{speaker_id}",
            json={"name": "Speaker A", "ip_address": "999.999.1.1", "port": 5004},
        )
        self.assertEqual(res.status_code, 400, res.text)
        self.assertIn("tidak valid", res.json()["detail"])

        speaker = database.get_speaker_by_id(speaker_id)
        self.assertEqual(speaker["ip_address"], "192.168.1.10")

    def test_save_settings_updates_and_trims_multicast_ip_and_port(self):
        res = self.client.put(
            "/api/settings",
            json={"multicast_ip": " 239.255.1.10 ", "multicast_port": " 5010 "},
        )
        self.assertEqual(res.status_code, 200, res.text)

        settings = database.get_settings()
        self.assertEqual(settings["multicast_ip"], "239.255.1.10")
        self.assertEqual(settings["multicast_port"], "5010")

    def test_save_settings_rejects_invalid_multicast_ip_and_port(self):
        invalid_ip_cases = ["", "   ", "not-an-ip", "pending-1"]
        for bad_ip in invalid_ip_cases:
            with self.subTest(multicast_ip=bad_ip):
                res = self.client.put("/api/settings", json={"multicast_ip": bad_ip})
                self.assertEqual(res.status_code, 400, res.text)

        invalid_port_cases = ["", "   ", "0", "70000", "abc"]
        for bad_port in invalid_port_cases:
            with self.subTest(multicast_port=bad_port):
                res = self.client.put("/api/settings", json={"multicast_port": bad_port})
                self.assertEqual(res.status_code, 400, res.text)


if __name__ == "__main__":
    unittest.main()
