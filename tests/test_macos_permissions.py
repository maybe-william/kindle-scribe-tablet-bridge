"""Permission control flow without loading macOS frameworks or opening a GUI."""
import subprocess
import sys
import types
import unittest
from unittest.mock import Mock, patch

from src import macos_permissions as permissions
from src import reference_screen


class PermissionTests(unittest.TestCase):
    def test_existing_authorization_does_not_prompt(self):
        for fn, api in ((permissions.require_accessibility, "_accessibility_functions"),
                        (permissions.require_screen_recording, "_screen_recording_functions")):
            with self.subTest(permission=fn.__name__):
                check, request = Mock(return_value=True), Mock()
                with patch.object(permissions, api, return_value=(check, request)):
                    fn()
                check.assert_called_once_with()
                request.assert_not_called()

    def test_missing_screen_permission_requests_os_and_accepts_grant(self):
        check, request = Mock(return_value=False), Mock(return_value=True)
        with patch.object(permissions, "_screen_recording_functions",
                          return_value=(check, request)):
            permissions.require_screen_recording()
        request.assert_called_once_with()

    def test_asynchronous_accessibility_request_is_not_grant(self):
        check, request = Mock(return_value=False), Mock(return_value=False)
        with patch.object(permissions, "_accessibility_functions",
                          return_value=(check, request)):
            with self.assertRaisesRegex(permissions.MacPermissionError, "Accessibility"):
                permissions.require_accessibility()
            # User enables access in Settings and retries Connect.
            check.return_value = True
            permissions.require_accessibility()
        request.assert_called_once_with()

    def test_authorization_can_change_during_prompt(self):
        check = Mock(side_effect=[False, True])
        request = Mock(return_value=False)
        with patch.object(permissions, "_screen_recording_functions",
                          return_value=(check, request)):
            permissions.require_screen_recording()
        request.assert_called_once_with()

    def test_background_capture_never_requests_permissions(self):
        check, request = Mock(return_value=False), Mock()
        with patch.object(permissions, "_screen_recording_functions",
                          return_value=(check, request)):
            with self.assertRaisesRegex(permissions.MacPermissionError, "Screen Recording"):
                permissions.require_screen_recording(prompt=False)
        request.assert_not_called()

    def test_failed_native_prompt_gives_actionable_permission_error(self):
        check, request = Mock(return_value=False), Mock(side_effect=OSError("native error"))
        with patch.object(permissions, "_screen_recording_functions",
                          return_value=(check, request)):
            with self.assertLogs("src", level="WARNING"):
                with self.assertRaisesRegex(permissions.MacPermissionError, "current .app bundle"):
                    permissions.require_screen_recording()
        request.assert_called_once_with()

    def test_old_os_without_screen_permission_api_does_not_invent_denial(self):
        with patch.object(permissions, "_screen_recording_functions", return_value=(None, None)):
            permissions.require_screen_recording()

    def test_capture_error_after_permission_is_distinct(self):
        quartz = types.ModuleType("Quartz")
        quartz.CGMainDisplayID = Mock(return_value=1)
        quartz.CGDisplayBounds = Mock(return_value=Mock())
        with patch.dict(sys.modules, {"Quartz": quartz}), \
                patch.object(reference_screen, "require_screen_recording") as check, \
                patch.object(reference_screen.sys, "platform", "darwin"), \
                patch.object(reference_screen.subprocess, "run",
                             side_effect=subprocess.CalledProcessError(1, "screencapture",
                                                                       stderr=b"capture failed")):
            with self.assertRaisesRegex(RuntimeError, "preflight passed.*capture failed"):
                reference_screen.capture_primary()
        check.assert_called_once_with(prompt=False)

    def test_capture_denial_prevents_any_screenshot(self):
        quartz = types.ModuleType("Quartz")
        quartz.CGMainDisplayID = Mock(return_value=1)
        quartz.CGDisplayBounds = Mock()
        with patch.dict(sys.modules, {"Quartz": quartz}), \
                patch.object(reference_screen, "require_screen_recording",
                             side_effect=permissions.MacPermissionError("denied")), \
                patch.object(reference_screen.sys, "platform", "darwin"), \
                patch.object(reference_screen.subprocess, "run") as capture:
            with self.assertRaises(permissions.MacPermissionError):
                reference_screen.capture_primary()
        capture.assert_not_called()


class GUIPermissionTests(unittest.TestCase):
    def test_mirror_denial_does_not_start_worker_and_stop_never_prompts(self):
        # No Tk window is created; call the actual GUI handler on a narrow mock.
        from src import gui
        app = Mock()
        app._running = True
        app._session.reference_status.return_value = ("idle", "")
        with patch.object(gui.sys, "platform", "darwin"), \
                patch.object(gui, "require_screen_recording",
                             side_effect=permissions.MacPermissionError("denied")) as require, \
                patch.object(gui.messagebox, "showwarning") as warning:
            gui.KindleTabletApp._request_reference(app, True)
            require.assert_called_once_with()
            warning.assert_called_once()
            app._session.request_reference.assert_not_called()
            gui.KindleTabletApp._request_reference(app, False)
            app._session.request_reference.assert_called_once_with(False)
            require.assert_called_once_with()

    def test_mirror_grant_starts_existing_session(self):
        from src import gui
        app = Mock()
        app._running = True
        app._session.reference_status.return_value = ("idle", "")
        with patch.object(gui.sys, "platform", "darwin"), \
                patch.object(gui, "require_screen_recording") as require:
            gui.KindleTabletApp._request_reference(app, True)
        require.assert_called_once_with()
        app._session.request_reference.assert_called_once_with(True)

    def test_connect_denial_before_acquiring_ssh(self):
        from src import gui
        app = Mock()
        app._session = None
        app._patch_busy = False
        app._collect_config.return_value.kindle.host = "kindle"
        with patch.object(gui.sys, "platform", "darwin"), \
                patch.object(gui, "require_accessibility",
                             side_effect=permissions.MacPermissionError("denied")) as require, \
                patch.object(gui.messagebox, "showwarning"), \
                patch.object(gui, "create_session") as create:
            gui.KindleTabletApp._do_connect(app)
        require.assert_called_once_with()
        create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
