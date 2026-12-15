"""Health observations must not launch a cleanup or turn a sync into a failure."""
import json
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from devcluster import cleanup, status
from tests.fakes import ClusterTest


class CurrentDiskHealth(unittest.TestCase):
    def observation(self, free, listing="device on /Volumes/test (apfs, local)"):
        config = SimpleNamespace(root=Path(__file__).parent, cleanup_machines={"test": {"floors": {"/Volumes/test": "10%"}}})
        space = SimpleNamespace(f_bavail=free, f_blocks=100, f_frsize=1024)
        with patch.object(cleanup.sys, "platform", "darwin"), \
                patch.object(cleanup.subprocess, "check_output", return_value=listing), \
                patch.object(cleanup.os.path, "ismount", side_effect=AssertionError), \
                patch.object(cleanup.os, "statvfs", return_value=space) as stat:
            row, = cleanup.disk_health(config, "test")
            if not listing.startswith("device on /Volumes/test "):
                stat.assert_not_called()
        return row.to_dict()

    def test_health_changes_only_at_boundaries(self):
        low = self.observation(9)
        self.assertEqual(low["state"], "warning")
        self.assertIn("10%", low["summary"])
        self.assertEqual(status._key({"items": [low]}), status._key({"items": [self.observation(1)]}))
        self.assertEqual(self.observation(10)["state"], "ok")
        self.assertEqual(self.observation(11), self.observation(80))
        missing = self.observation(90, "system on / (apfs)")
        self.assertEqual(missing["state"], "warning")
        self.assertIn("not mounted", missing["summary"])
        self.assertEqual(self.observation(90)["state"], "ok")

    def test_replacement_disk_is_never_measured(self):
        config = SimpleNamespace(root=Path("config"), cleanup_machines={"test": {"floors": {"/data": "10%"}}})
        good = SimpleNamespace(f_bavail=70, f_blocks=100, f_frsize=1024)
        with patch.object(Path, "is_file", return_value=True), \
                patch.object(cleanup.sys, "platform", "linux"), \
                patch.object(cleanup.os.path, "ismount", return_value=True), \
                patch.object(cleanup.subprocess, "run") as verify, \
                patch.object(cleanup.os, "statvfs", return_value=good) as stat:
            for code, text in [(3, "not mounted"), (4, "wrong identity"), (1, "cannot read")]:
                verify.return_value.returncode = code
                row, = cleanup.disk_health(config, "test")
                self.assertEqual(row.state, "warning")
                self.assertIn(text, row.summary)
            stat.assert_not_called()
            verify.return_value.returncode = 0
            row, = cleanup.disk_health(config, "test")
            self.assertEqual(row.state, "ok")
            stat.assert_called_once_with("/data")

    def test_failed_inspection_is_distinct(self):
        external = [{"path": "/Volumes/test"}]
        with patch.object(cleanup.sys, "platform", "darwin"), \
                patch.object(cleanup.subprocess, "check_output", side_effect=subprocess.TimeoutExpired("mount", 10)), \
                patch.object(cleanup.os, "statvfs", side_effect=AssertionError):
            self.assertTrue(cleanup.measure(external)[0]["unreadable"])
        with patch.object(cleanup.os, "statvfs", side_effect=PermissionError):
            self.assertTrue(cleanup.measure([{"path": "/"}])[0]["unreadable"])


class PublishedHealth(ClusterTest):
    def test_sync_and_fleet_status(self):
        self.world.config(
            '[[nightly]]\nname = "disk-cleanup"\nrun = \'touch "$HOME/unexpected"\'\n',
            {"laptop": 'mode = "on"'},
            {"cleanup.toml": 'command = "true"\n[machines.laptop]\nfloors = { "/" = "1K", "/absent-drive" = "5%" }\n'})
        machine = self.world.machine("laptop")
        noon = time.mktime((*time.localtime()[:3], 12, 0, 0, 0, 0, -1))
        result = machine.run("sync", now=noon)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertState(machine, "disk-cleanup", "ok")
        self.assertState(machine, "/", "ok")
        self.assertState(machine, "/absent-drive", "warning")
        plain = machine.run("status").stdout
        self.assertIn("1 warning", plain)
        self.assertIn("Warnings:", plain)
        self.assertIn("laptop  disk /absent-drive: drive is not mounted", plain)
        data = json.loads(machine.run("status", "--json").stdout)
        self.assertIn(machine.item("/absent-drive"), data["laptop"]["items"])
        self.assertFalse(machine.path("unexpected").exists())
