"""Headless CLI uses explicit SSH configuration and preflights local permissions."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from src import main
from src.config import Config, KindleConfig, save_config, load_config
from src.macos_permissions import MacPermissionError
from tests.kindle_stub import KindleStub, HOST, USER, PASSWORD, DEVICE


class CLITests(unittest.TestCase):
    def test_help_without_native_or_network_io(self):
        p=subprocess.run([sys.executable,"-m","src.main","--help"],capture_output=True,text=True,timeout=10)
        self.assertEqual(p.returncode,0,p.stderr)
        self.assertIn("--install-patches",p.stdout)
        self.assertNotIn("--clear-screen",p.stdout)
        self.assertNotIn("--mode",p.stdout)

    def test_device_discovery_real_ssh_without_native_injection(self):
        with KindleStub() as stub, tempfile.TemporaryDirectory() as d:
            p=Path(d)/"known_hosts"
            stub.write_known_hosts(p)
            proc=subprocess.run([sys.executable,"-m","src.main","--config",str(Path(d)/"profile.json"),
                "--host",HOST,"--port",str(stub.port),"--user",USER,"--password",PASSWORD,
                "--known-hosts",str(p),"--list-devices"],capture_output=True,text=True,timeout=20)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertIn(DEVICE,proc.stdout)
            self.assertIn("Wacom Digitizer",proc.stdout)
        self.assertFalse(stub.errors,stub.errors)

    def test_config_overrides_remember_key_but_not_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/"profile.json"
            save_config(Config(KindleConfig(host="old",key_path="~/.ssh/key")),p)
            args=main.parser().parse_args(["--config",str(p),"--host","new","--ask-password"])
            with patch.object(main.getpass,"getpass",return_value="test only"):
                cfg=main.configured(args)
            self.assertEqual(cfg.kindle.host,"new")
            self.assertEqual(cfg.kindle.key_path,"")
            self.assertEqual(cfg.kindle.password,"test only")
            save_config(cfg,p)
            self.assertEqual(load_config(p).kindle.password,"")

    def test_permission_denial_never_opens_session(self):
        with patch.object(main,"check_permissions",side_effect=MacPermissionError("denied")), \
                patch.object(main,"create_session") as create:
            with self.assertRaises(MacPermissionError):
                main.run_drawing(Config())
            create.assert_not_called()

    def test_install_both_patches_without_opening_drawing_backend(self):
        with tempfile.TemporaryDirectory() as d, \
                patch.object(main,"change_rotation_patch",return_value="rotation installed") as rotation, \
                patch.object(main,"change_screen_patch",return_value="screen installed") as screen, \
                patch.object(main,"check_permissions") as permissions:
            for action, install in (("--install-patches",True),("--remove-patches",False)):
                self.assertEqual(main.main(["--config",str(Path(d)/"profile.json"),
                                           "--host","kindle",action]),0)
                self.assertEqual(rotation.call_args.args[1],install)
                self.assertEqual(screen.call_args.args[1],install)
            permissions.assert_not_called()

    def test_cli_waits_for_session_and_closes_on_controller_thread(self):
        session = Mock()
        session.start.return_value = True
        session.failures.return_value = []
        with patch.object(main, "check_permissions"), patch.object(main, "create_session", return_value=session):
            self.assertEqual(main.run_drawing(Config()), 0)
        self.assertEqual([c[0] for c in session.method_calls], ["start", "wait", "close", "failures"])

    def test_partial_session_start_failure_returns_nonzero_and_closes(self):
        session = Mock()
        session.start.side_effect = RuntimeError("setup failed")
        session.failures.return_value = []
        with patch.object(main, "check_permissions"), patch.object(main, "create_session", return_value=session):
            self.assertEqual(main.run_drawing(Config()), 1)
        session.wait.assert_not_called()
        session.close.assert_called_once()

    def test_invalid_config_does_not_connect(self):
        with tempfile.TemporaryDirectory() as d, patch.object(main,"KindleConnector") as connector:
            p=Path(d)/"profile.json"
            p.write_text('{"mode":"tcp"}')
            self.assertEqual(main.main(["--config",str(p),"--host","kindle","--list-devices"]),1)
            connector.assert_not_called()
