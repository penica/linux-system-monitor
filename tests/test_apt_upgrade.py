import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("transfer", Path(__file__).resolve().parents[1] / "tools/cold-transfer.py")
transfer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transfer)


class UpgradeRecoveryTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.incoming = root / "incoming"
        self.journal = root / "journal"
        for name, value in (("INCOMING", self.incoming), ("JOURNAL", self.journal)):
            scoped = patch.object(transfer, name, value)
            scoped.start()
            self.addCleanup(scoped.stop)
        self.units = {"web.service": {"enabled": "disabled", "active": True}}
        self.state = {"prefix": "previous-monitor", "units": self.units}

    def test_abort_restores_original_units_and_keeps_external_import(self):
        self.journal.write_text(json.dumps(self.state))
        self.incoming.mkdir()
        (self.incoming / "manifest.json").write_text("{}")
        with patch.object(transfer, "installed_prefix", return_value=self.state["prefix"]), \
             patch.object(transfer, "restore_units") as restore:
            transfer.abort_upgrade()
            transfer.abort_upgrade()
        restore.assert_called_once_with(self.state["prefix"], self.units)
        self.assertTrue((self.incoming / "manifest.json").is_file())
        self.assertFalse(self.journal.exists())

    def test_failed_service_start_can_be_retried_after_import(self):
        done = self.incoming.with_name("incoming.applied")
        done.mkdir()
        (done / "apt-upgrade.json").write_text(json.dumps(self.state))
        self.journal.write_text(json.dumps(self.state))
        with patch.object(transfer, "restore_units", side_effect=[RuntimeError("test stop"), None]) as restore:
            with self.assertRaises(RuntimeError):
                transfer.finish_upgrade()
            self.assertTrue(self.journal.exists())
            self.assertFalse((done / "units-restored").exists())
            transfer.finish_upgrade()
        self.assertEqual(restore.call_count, 2)
        self.assertTrue((done / "units-restored").exists())
        self.assertFalse(self.journal.exists())

    def test_active_disabled_unit_restarts_without_enabling_it(self):
        with patch.object(transfer.subprocess, "run") as run:
            transfer.restore_units("previous-monitor", self.units)
        commands = [args.args[0] for args in run.call_args_list]
        self.assertIn(["systemctl", "--no-reload", "disable", "previous-monitor-web.service"], commands)
        self.assertIn(["systemctl", "start", "previous-monitor-web.service"], commands)
