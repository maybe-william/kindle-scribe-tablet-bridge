"""Terminal prototype of the V0 permission, connect and setup flow."""
from __future__ import annotations

import getpass
from pathlib import Path
import shlex
import sys
import warnings

import paramiko

from .config import load_config, save_config, validate_config
from .koreader_setup import inspect_setup, install_missing
from .macos_permissions import MacPermissionError


class _Quit(Exception):
    """The user requested exit from the terminal flow."""


def _connection_guidance(exc, config, write, platform_name):
    write(f"Connection/setup failed: {exc}")
    if isinstance(exc, paramiko.BadHostKeyException):
        write("SSH host key changed. Verify the Kindle identity before updating known_hosts.")
    elif isinstance(exc, paramiko.AuthenticationException):
        write("Check the SSH username, password or private key and passphrase.")
    elif isinstance(exc, paramiko.SSHException) and "known_hosts" in str(exc):
        k = config.kindle
        command = f"ssh -p {k.port} {shlex.quote(k.username + '@' + k.host)}"
        write("Unknown SSH host key. Verify the Kindle's fingerprint independently, then")
        write(f"establish trust using your normal SSH client: {command}")
        write("Do not accept an unexpected or changed fingerprint.")
        if k.known_hosts_path:
            write(f"Make sure the verified key is also in {k.known_hosts_path}.")
    elif "KOReader installation not found" in str(exc):
        write("Check that KOReader is installed at /mnt/us/koreader before retrying.")
    else:
        write("Check the Kindle address, SSH port, Wi-Fi connection and that KOReader SSH is running.")
        if platform_name == "darwin":
            write("If macOS shows a Local Network permission prompt, allow access and retry.")
            write("If listed in System Settings > Privacy & Security > Local Network, enable the responsible app.")
        elif platform_name == "win32":
            write("Check Windows network reachability and any applicable firewall policy.")


def _prompt_login(config, read, secret):
    k = config.kindle
    k.host = read("SSH host", k.host)
    if not k.host:
        raise ValueError("Enter the Kindle SSH host")
    # Keep entered values as in-memory defaults on retries; never save secrets.
    try:
        port = int(read("SSH port", str(k.port)))
    except ValueError:
        raise ValueError("SSH port must be from 1 to 65535") from None
    if not 1 <= port <= 65535:
        raise ValueError("SSH port must be from 1 to 65535")
    k.port = port
    k.username = read("SSH username", k.username)
    default = "k" if k.key_path else "p"
    method = read("Authentication: [p]assword, private [k]ey, SSH [a]gent", default).lower()
    k.password = k.key_passphrase = ""
    if method == "k":
        k.key_path = read("SSH private key file", k.key_path)
        if not k.key_path or not Path(k.key_path).expanduser().is_file():
            raise ValueError("Choose an existing SSH private key file (not the .pub file)")
        k.key_passphrase = secret("Private-key passphrase (Enter if none): ")
    elif method == "p":
        k.key_path = ""
        k.password = secret("SSH password: ")
        if not k.password:
            raise ValueError("Enter an SSH password, or select SSH agent authentication")
    elif method == "a":
        k.key_path = ""
    else:
        raise ValueError("Choose p, k or a for authentication")
    validate_config(config, require_host=True)


def _hidden_input(prompt):
    # Do not silently fall back to echoing a password on a non-interactive
    # input stream; scripted callers should use the explicit CLI or test seam.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise RuntimeError("Hidden credential entry needs an interactive terminal") from None


def run_guided(path, *, check_permissions, run_drawing, read_input=input,
               secret=_hidden_input, write=print, inspect=inspect_setup,
               install=install_missing, platform_name=None):
    """Run the terminal flow; the drawing kernel remains unchanged."""
    platform_name = platform_name or sys.platform

    def read(label, default=""):
        answer = read_input(f"{label}" + (f" [{default}]" if default else "") + ": ").strip()
        if answer.lower() == ":q":
            raise _Quit
        return answer or default

    def permission_step():
        if platform_name == "darwin":
            write("Checking Accessibility and Screen Recording permissions...")
        elif platform_name == "win32":
            write("Checking Windows pen input and desktop capture...")
        else:
            write("Checking platform compatibility...")
        try:
            check_permissions()
        except MacPermissionError as exc:
            write(str(exc))
            write("Open System Settings > Privacy & Security, grant the missing permissions,")
            write("then quit/restart the terminal or responsible app and run kindle-scribe-tablet-bridge again.")
            return False
        except RuntimeError as exc:
            write(str(exc))
            if platform_name == "win32":
                write("Use an unlocked Windows desktop; no macOS permission prompts are required.")
            return False
        write("Local drawing permissions ready.")
        if platform_name == "darwin":
            write("Local Network: ordinary Terminal commands normally have access; SSH will check reachability.")
        elif platform_name == "win32":
            write("Windows desktop APIs are ready; SSH will check network reachability.")
        return True

    write("kindle-scribe-tablet-bridge — guided tablet setup")
    write("Type :q at a visible prompt to quit. During drawing, Ctrl-C disconnects.")
    try:
        if not permission_step():
            return 1
        config = load_config(path)
        while True:
            write("\nConnect to Kindle")
            try:
                _prompt_login(config, read, secret)
            except ValueError as exc:
                write(str(exc))
                continue
            try:
                check_permissions()
            except MacPermissionError as exc:
                write(str(exc))
                write("Grant permissions and restart the terminal or app before reconnecting.")
                return 1
            except RuntimeError as exc:
                write(str(exc))
                return 1
            try:
                write("Connecting over SSH to check KOReader (no screen takeover yet)...")
                report = inspect(config)
            except Exception as exc:
                _connection_guidance(exc, config, write, platform_name)
                continue
            # Inspection has authenticated and closed its read-only SSH
            # connection; preserve only non-secret connection preferences.
            try:
                save_config(config, path)
            except OSError as exc:
                write(f"Could not save connection preferences: {exc}")
            write("SSH connection verified.")
            for item in report.patches:
                write(f"  {item.patch.filename}: {item.state.value}")
            if report.conflicts:
                write("Different patch content found. Nothing will be overwritten.")
                write("Back up and resolve the conflicting file(s) on the Kindle, then reconnect.")
                continue
            if report.missing:
                write("The missing KOReader patches must be installed before drawing.")
                while True:
                    choice = read("[i]nstall missing, [v]iew Lua source, [c]ancel", "c").lower()
                    if choice == "v":
                        for item in report.patches:
                            write(f"--- {item.patch.filename} ---")
                            write(item.patch.source)
                        continue
                    if choice == "c":
                        write("Installation cancelled; disconnected.")
                        break
                    if choice == "i":
                        try:
                            install(config, report, progress=write)
                        except Exception as exc:
                            write(f"Installation failed: {type(exc).__name__}: {str(exc).strip() or 'no diagnostic supplied'}")
                            write("Some files may have been installed; the next check will inspect both again.")
                        else:
                            write("Installation complete. Restart KOReader, then re-enable SSH.")
                            read("Press Enter after restarting KOReader and SSH (:q to quit)")
                        break
                    write("Choose i, v or c.")
                continue
            if not report.ready:
                write(f"KOReader is not ready: {report.readiness_error}")
                write("Restart KOReader, re-enable SSH and reconnect. No takeover requested.")
                read("Press Enter when ready to reconnect (:q to quit)")
                continue
            write("Both required patches are installed and their readiness files are present.")
            choice = read("Start mirrored drawing now? [y/n]", "y").lower()
            if choice != "y":
                write("Disconnected; no takeover requested.")
                continue
            write("Opening a drawing session. Ctrl-C disconnects and restores KOReader.")
            try:
                status = run_drawing(config)
            except MacPermissionError as exc:
                write(str(exc))
                write("Grant permissions, restart the terminal or app, and run again.")
                return 1
            except RuntimeError as exc:
                write(str(exc))
                return 1
            if status == 0:
                write("Disconnected. You can reconnect or type :q to quit.")
            else:
                write("Drawing session ended with an error. Review the diagnostic above.")
                write("If screen restoration was not confirmed, wait for the 30-second lease to expire.")
                write("If KOReader was not ready, restart it and re-enable SSH before retrying.")
    except (_Quit, EOFError, KeyboardInterrupt):
        write("\nExiting kindle-scribe-tablet-bridge.")
        return 0
