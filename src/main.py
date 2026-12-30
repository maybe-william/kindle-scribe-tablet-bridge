"""Headless kindle-scribe-tablet-bridge application; the GUI will reuse create_session."""
from __future__ import annotations

import argparse
import getpass
import logging
from pathlib import Path
import signal
import sys

from .config import CONFIG_PATH, load_config, save_config, validate_config
from .connector import KindleConnector
from .koreader_patch import change_rotation_patch
from .koreader_screen import ScreenLease, RENEW_SECONDS, change_screen_patch
from .macos_permissions import MacPermissionError, require_accessibility, require_screen_recording
from .pen_handler import TabletHandler
from .reference_screen import FrameTransport, capture_primary
from .regional_screen import HybridReferenceScreen, region_capture_for
from .session import TabletSession

log = logging.getLogger(__name__)


def make_backend():
    """Select the OS adapter only at the native boundary."""
    if sys.platform == "darwin":
        from .macos_backend import MacOSInputBackend
        return MacOSInputBackend()
    if sys.platform == "win32":
        from .windows_backend import WindowsInputBackend
        return WindowsInputBackend()
    raise RuntimeError(_unsupported_platform())


def _unsupported_platform():
    platform = "Linux" if sys.platform.startswith("linux") else sys.platform
    return (f"Native drawing is not implemented on {platform}. "
            "Use macOS or Windows 10 version 1809+ / Windows 11. "
            "SSH maintenance commands remain available.")


def check_permissions():
    if sys.platform == "win32":
        from .windows_backend import check_windows
        check_windows()
        return
    if sys.platform != "darwin":
        raise RuntimeError(_unsupported_platform())
    # Request/check both independently so the first denial does not hide
    # the other required permission from the user.
    missing = []
    for require in (require_accessibility, require_screen_recording):
        try:
            require()
        except MacPermissionError as exc:
            missing.append(str(exc))
    if missing:
        raise MacPermissionError("\n\n".join(missing))


def create_session(config, *, connector=None, backend_factory=make_backend,
                   capture=capture_primary, capture_region=None, lease=None):
    """Build one KOReader-only, always-mirrored session.

    The injected backend/capture seams allow the complete pipeline to run on
    any test host without moving the mouse or capturing a desktop.
    """
    connector = connector if connector is not None else KindleConnector(config)
    lease = lease if lease is not None else ScreenLease()

    def reference_factory(connection, handler):
        reference = HybridReferenceScreen(
            FrameTransport(connection.ssh, lease.token), handler.reference_calibration,
            handler.reference_position, capture,
            capture_region=capture_region or region_capture_for(capture),
            wake_event=handler.reference_wake_event(), fps=config.tablet.mirror_fps)
        reference.request(True)
        return reference

    return TabletSession(config, connector, backend_factory, TabletHandler,
                         lambda c: lease.start(c.ssh), lambda c: lease.stop(c.ssh),
                         clear_screen=True, heartbeat=lambda: lease.renew(connector.ssh),
                         heartbeat_interval=RENEW_SECONDS, reference_factory=reference_factory)


def parser():
    p = argparse.ArgumentParser(description="Use a KOReader Kindle Scribe as a mirrored pen tablet. Run with no arguments for guided setup.")
    p.add_argument("--config", type=Path, default=CONFIG_PATH)
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--user", dest="username")
    auth = p.add_mutually_exclusive_group()
    auth.add_argument("--password", help="SSH password; prefer --ask-password to avoid shell history")
    auth.add_argument("--ask-password", action="store_true")
    auth.add_argument("--key-file", dest="key_path", help="SSH private key corresponding to your public key")
    p.add_argument("--ask-key-passphrase", action="store_true")
    p.add_argument("--known-hosts", dest="known_hosts_path")
    p.add_argument("--pen-device")
    p.add_argument("--event-bits", type=int, choices=(32, 64))
    p.add_argument("--screen-region", type=float, nargs=4, metavar=("X", "Y", "W", "H"))
    p.add_argument("--mirror-fps", type=int, help="Regional capture target (1–30 FPS; default 15)")
    p.add_argument("--save-config", action="store_true")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--list-devices", action="store_true")
    action.add_argument("--install-patches", action="store_true")
    action.add_argument("--remove-patches", action="store_true")
    p.add_argument("--verbose", action="store_true")
    return p


def configured(args):
    config = load_config(args.config)
    for name in ("host", "port", "username", "key_path", "known_hosts_path", "password"):
        value = getattr(args, name)
        if value is not None:
            setattr(config.kindle, name, value)
    if args.password is not None or args.ask_password:
        config.kindle.key_path = ""
        if args.ask_password:
            config.kindle.password = getpass.getpass("Kindle SSH password: ")
    if args.ask_key_passphrase:
        if not config.kindle.key_path:
            raise ValueError("Select an SSH private key before requesting its passphrase")
        config.kindle.key_passphrase = getpass.getpass("SSH private-key passphrase: ")
    for name in ("pen_device", "event_bits"):
        value = getattr(args, name)
        if value is not None:
            setattr(config, name, value)
    if args.mirror_fps is not None:
        config.tablet.mirror_fps = args.mirror_fps
    if args.screen_region is not None:
        config.tablet.screen_region = tuple(args.screen_region)
    validate_config(config, require_host=True)
    return config


def run_drawing(config):
    check_permissions()  # No SSH or takeover until local authorization succeeds.
    session = create_session(config)
    previous = {}
    failure = False
    start_attempted = False
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, lambda *_: session.request_stop())
        start_attempted = True
        if session.start():
            log.info("Tablet connected. Press Ctrl-C to disconnect and restore KOReader.")
            session.wait()
    except Exception as exc:
        log.error("Drawing session failed: %s", exc)
        failure = True
    finally:
        try:
            # start() claims lifecycle ownership even if it raises.
            if start_attempted:
                session.close()
                for report in session.failures():
                    log.error("%s", report)
                    failure = True
        except Exception as exc:
            log.error("Session cleanup failed: %s; the KOReader lease will expire", exc)
            failure = True
        finally:
            for sig, old in previous.items():
                signal.signal(sig, old)
    return int(failure)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s: %(message)s")
    # Paramiko DEBUG output is much noisier than the pen/mirror diagnostics.
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    try:
        if not argv:
            from .guided import run_guided
            return run_guided(args.config, check_permissions=check_permissions,
                              run_drawing=run_drawing, platform_name=sys.platform)
        config = configured(args)
        if args.save_config:
            save_config(config, args.config)
        if args.list_devices:
            c = KindleConnector(config)
            try:
                c.connect()
                for name, label in c.detect_devices().items():
                    print(f"/dev/input/{name}: {label}")
            finally:
                c.stop()
            return 0
        if args.install_patches or args.remove_patches:
            install = args.install_patches
            print(change_rotation_patch(config.kindle, install))
            print(change_screen_patch(config.kindle, install))
            print("Restart KOReader before reconnecting.")
            return 0
        return run_drawing(config)
    except (Exception, KeyboardInterrupt) as exc:
        log.error("%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
