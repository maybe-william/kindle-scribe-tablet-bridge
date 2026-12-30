"""Exercise the terminal flow without native permissions or physical input."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import paramiko

from src import main
from src.config import load_config
from src.guided import run_guided
from src.koreader_setup import PATCHES, PatchState, PatchStatus, SetupReport
from src.macos_permissions import MacPermissionError


def report(first=PatchState.INSTALLED, second=PatchState.INSTALLED, error=""):
    return SetupReport(tuple(PatchStatus(p, state) for p, state in zip(PATCHES, (first, second))), error)


class GuidedTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "profile.json"
        self.messages = []
        self.permissions = Mock()
        self.drawing = Mock(return_value=0)
        self.inspect = Mock(return_value=report())
        self.install = Mock()
        self.secret = Mock(return_value="password-for-test-only")

    def run_flow(self, answers, platform_name="darwin"):
        self.input = Mock(side_effect=answers)
        return run_guided(self.path, check_permissions=self.permissions,
                          run_drawing=self.drawing, read_input=self.input,
                          secret=self.secret, write=self.messages.append,
                          inspect=self.inspect, install=self.install, platform_name=platform_name)

    @property
    def output(self):
        return "\n".join(self.messages)

    def test_no_args_dispatches_to_guided_flow(self):
        with patch("src.guided.run_guided", return_value=0) as wizard, patch.object(main, "configured") as config:
            self.assertEqual(main.main([]), 0)
        wizard.assert_called_once()
        config.assert_not_called()

    def test_both_permissions_are_checked_before_any_ssh(self):
        with patch.object(main.sys, "platform", "darwin"), \
             patch.object(main, "require_accessibility", side_effect=MacPermissionError("Accessibility denied")) as access, \
             patch.object(main, "require_screen_recording", side_effect=MacPermissionError("Screen Recording denied")) as screen:
            with self.assertRaisesRegex(MacPermissionError, "Accessibility denied[\\s\\S]*Screen Recording denied"):
                main.check_permissions()
        access.assert_called_once()
        screen.assert_called_once()
        self.permissions.side_effect = MacPermissionError("Screen Recording denied")
        self.assertEqual(self.run_flow([]), 1)
        self.input.assert_not_called()
        self.inspect.assert_not_called()
        self.drawing.assert_not_called()
        self.assertIn("quit/restart", self.output)
        self.assertFalse(self.path.exists())

    def test_windows_guided_flow_has_windows_preflight_and_no_mac_advice(self):
        self.inspect.side_effect = [TimeoutError("network"), report()]
        self.assertEqual(self.run_flow(["kindle", "", "", "", "", "", "", "", "y", ":q"],
                                       platform_name="win32"), 0)
        self.assertIn("Windows pen input and desktop capture", self.output)
        self.assertIn("Windows network reachability", self.output)
        self.assertNotIn("Accessibility", self.output)
        self.assertNotIn("Local Network permission", self.output)
        self.drawing.assert_called_once()

    def test_linux_guided_flow_exits_before_asking_for_login(self):
        self.permissions.side_effect = RuntimeError("Native drawing is not implemented on Linux")
        self.assertEqual(self.run_flow([], platform_name="linux"), 1)
        self.assertIn("not implemented on Linux", self.output)
        self.input.assert_not_called()
        self.inspect.assert_not_called()

    def test_permission_revoked_while_entering_credentials_prevents_ssh(self):
        self.permissions.side_effect = [None, MacPermissionError("access revoked")]
        self.assertEqual(self.run_flow(["kindle", "", "", ""]), 1)
        self.inspect.assert_not_called()
        self.assertIn("access revoked", self.output)

    def test_rejected_password_retries_then_disconnect_returns_to_host(self):
        self.inspect.side_effect = [paramiko.AuthenticationException("bad password"), report()]
        # host, port, user, method; retry with same defaults; start; quit
        self.assertEqual(self.run_flow(["kindle.local", "", "", "", "", "", "", "", "y", ":q"]), 0)
        self.assertEqual(self.inspect.call_count, 2)
        self.drawing.assert_called_once()
        self.assertIn("Check the SSH username", self.output)
        self.assertIn("Disconnected.", self.output)
        self.assertNotIn("password-for-test-only", self.path.read_text())
        self.assertEqual(load_config(self.path).kindle.host, "kindle.local")

    def test_missing_patch_code_review_and_cancel_never_installs_or_draws(self):
        self.inspect.return_value = report(second=PatchState.MISSING)
        self.assertEqual(self.run_flow(["kindle", "", "", "", "v", "c", ":q"]), 0)
        self.assertIn(PATCHES[0].source, self.output)
        self.assertIn(PATCHES[1].source, self.output)
        self.assertIn("Installation cancelled", self.output)
        self.install.assert_not_called()
        self.drawing.assert_not_called()

    def test_install_requires_restart_and_rechecks_both_before_drawing(self):
        self.inspect.side_effect = [
            report(first=PatchState.MISSING),
            report(error="publisher not initialized"),
            report(),
        ]
        self.assertEqual(self.run_flow([
            "kindle", "", "", "", "i", "",
            "", "", "", "", "",
            "", "", "", "", "y", ":q",
        ]), 0)
        self.assertEqual(self.inspect.call_count, 3)
        self.install.assert_called_once()
        self.assertEqual(self.install.call_args.args[1].missing, (PATCHES[0],))
        self.drawing.assert_called_once()
        self.assertIn("Installation complete. Restart KOReader", self.output)
        self.assertIn("KOReader is not ready", self.output)
        self.assertIn("Both required patches", self.output)

    def test_install_failure_with_empty_exception_shows_diagnostic_and_retries(self):
        self.inspect.return_value = report(second=PatchState.MISSING)
        self.install.side_effect = EOFError()
        self.assertEqual(self.run_flow(["kindle", "", "", "", "i", ":q"]), 0)
        self.assertIn("Installation failed: EOFError", self.output)
        self.assertIn("no diagnostic supplied", self.output)
        self.drawing.assert_not_called()
        self.assertIn("kindle-scribe-tablet-bridge", self.output)

    def test_conflict_is_never_overwritten(self):
        self.inspect.return_value = report(first=PatchState.CONFLICT, second=PatchState.MISSING)
        self.assertEqual(self.run_flow(["kindle", "", "", "", ":q"]), 0)
        self.assertIn("Nothing will be overwritten", self.output)
        self.install.assert_not_called()
        self.drawing.assert_not_called()

    def test_key_file_remembered_without_passphrase_and_decline_capture(self):
        key = self.path.parent / "test-private-key"
        key.write_text("synthetic fixture, not an actual key")
        self.assertEqual(self.run_flow(["kindle", "", "", "k", str(key), "n", ":q"]), 0)
        saved = load_config(self.path)
        self.assertEqual(saved.kindle.key_path, str(key))
        self.assertEqual(saved.kindle.key_passphrase, "")
        self.assertNotIn("password-for-test-only", self.path.read_text())
        self.drawing.assert_not_called()

    def test_unknown_host_is_not_automatically_trusted(self):
        self.inspect.side_effect = paramiko.SSHException("Server 'kindle' not found in known_hosts")
        self.assertEqual(self.run_flow(["kindle", "", "", "", ":q"]), 0)
        self.assertIn("Verify the Kindle", self.output)
        self.assertIn("ssh -p 22 root@kindle", self.output)
        self.assertNotIn("password-for-test-only", self.output)
        self.install.assert_not_called()
        self.drawing.assert_not_called()
        self.assertFalse(self.path.exists())

    def test_network_failure_prompts_to_check_local_network_and_retry(self):
        self.inspect.side_effect = TimeoutError("connection timed out")
        self.assertEqual(self.run_flow(["kindle", "", "", "", ":q"]), 0)
        self.assertIn("Local Network", self.output)
        self.assertIn("Check the Kindle address", self.output)
        self.drawing.assert_not_called()

    def test_drawing_error_returns_to_login_with_lease_notice(self):
        self.drawing.return_value = 1
        self.assertEqual(self.run_flow(["kindle", "", "", "", "y", ":q"]), 0)
        self.assertIn("30-second lease", self.output)
        self.drawing.assert_called_once()
