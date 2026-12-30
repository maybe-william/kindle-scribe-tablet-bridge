"""Verify the setup inventory with a local shell and loopback SSH, not a Kindle."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from src.config import Config, KindleConfig
from src.koreader_setup import (
    PATCHES, PatchState, SetupReport, PatchStatus, inspect_patches, inspect_setup,
    install_missing,
)
from tests.kindle_stub import KindleStub, HOST, USER, PASSWORD, DEVICE


class SetupTests(unittest.TestCase):
    def test_shell_probe_distinguishes_missing_matching_conflict_and_symlink(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "patches").mkdir()
            def query(command):
                result = subprocess.run(
                    ["sh", "-c", command.replace("/mnt/us/koreader", str(root))],
                    capture_output=True, text=True, timeout=3)
                if result.returncode:
                    raise RuntimeError(result.stderr)
                return result.stdout
            connector = Mock()
            connector.query.side_effect = query
            first, second = (root / "patches" / p.filename for p in PATCHES)
            self.assertEqual([s.state for s in inspect_patches(connector)], [PatchState.MISSING]*2)
            first.write_text(PATCHES[0].source)
            second.write_text("different code")
            self.assertEqual([s.state for s in inspect_patches(connector)], [
                PatchState.INSTALLED, PatchState.CONFLICT])
            second.unlink()
            second.symlink_to(first)
            self.assertEqual(inspect_patches(connector)[1].state, PatchState.CONFLICT)
            self.assertEqual(first.read_text(), PATCHES[0].source)

    def test_actual_loopback_inspection_then_install_only_missing_and_reinspect(self):
        with tempfile.TemporaryDirectory() as d, KindleStub(
            koreader_angle=0, patches={PATCHES[0].path: PATCHES[0].source}, screen_ready=False, max_exec_bytes=4096,
        ) as stub:
            known_hosts=Path(d)/"known_hosts"
            stub.write_known_hosts(known_hosts)
            config=Config(KindleConfig(host=HOST,port=stub.port,username=USER,password=PASSWORD,
                                       known_hosts_path=str(known_hosts)))
            first=inspect_setup(config)
            self.assertEqual(first.missing, (PATCHES[1],))
            messages=[]
            install_missing(config,first,progress=messages.append)
            self.assertIn(PATCHES[1].filename,messages[0])
            second=inspect_setup(config)
            self.assertEqual(second.missing,())
            self.assertEqual(second.conflicts,())
            self.assertFalse(second.ready)
            self.assertTrue(second.readiness_error)
            stub.screen_ready=True
            self.assertTrue(inspect_setup(config).ready)
            self.assertIsNone(stub.screen_snapshot()[0])
            self.assertNotIn(f"cat {DEVICE}",stub.commands)
        self.assertFalse(stub.errors,stub.errors)

    def test_both_missing_install_through_size_limited_ssh(self):
        with tempfile.TemporaryDirectory() as d, KindleStub(
            koreader_angle=0, patches={}, screen_ready=False, max_exec_bytes=4096,
        ) as stub:
            known_hosts = Path(d) / "known_hosts"
            stub.write_known_hosts(known_hosts)
            config = Config(KindleConfig(host=HOST, port=stub.port, username=USER,
                                         password=PASSWORD, known_hosts_path=str(known_hosts)))
            first = inspect_setup(config)
            self.assertEqual(first.missing, PATCHES)
            install_missing(config, first)
            second = inspect_setup(config)
            self.assertEqual(second.missing, ())
            self.assertEqual(second.conflicts, ())
            self.assertIsNone(stub.screen_snapshot()[0])
        self.assertFalse(stub.errors, stub.errors)

    def test_conflict_refuses_install_even_if_other_patch_missing(self):
        report=SetupReport((PatchStatus(PATCHES[0],PatchState.CONFLICT),
                            PatchStatus(PATCHES[1],PatchState.MISSING)))
        with patch("src.koreader_setup.koreader_patch.change_rotation_patch") as rotation, \
             patch("src.koreader_setup.koreader_screen.change_screen_patch") as screen:
            with self.assertRaisesRegex(RuntimeError,"conflicting"):
                install_missing(Config(),report)
        rotation.assert_not_called()
        screen.assert_not_called()

    def test_failed_inspection_closes_ssh_connection(self):
        connector=Mock()
        connector.query.side_effect=RuntimeError("remote read failed")
        with self.assertRaisesRegex(RuntimeError,"remote read failed"):
            inspect_setup(Config(),connector_factory=lambda _:connector)
        connector.stop.assert_called_once()
