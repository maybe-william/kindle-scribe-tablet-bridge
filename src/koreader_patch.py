"""Install/remove the standalone KOReader orientation publisher over SSH."""
from __future__ import annotations

import socket
import threading
import time

import paramiko

from .config import KindleConfig
from .connector import configure_ssh_client, ssh_connect_kwargs

PATCH_PATH = "/mnt/us/koreader/patches/2-tablet-rotation.lua"
STATE_PATH = "/tmp/koreader-rotation"
LUA_SOURCE = r'''local Screen = require("device").screen

local function publishRotation()
    local mode = Screen:getRotationMode()

    if type(mode) ~= "number" then
        return
    end

    local file = io.open("/tmp/koreader-rotation", "w")
    if file then
        file:write(tostring(mode * 90), "\n")
        file:close()
    end
end

local original = Screen.setRotationMode

function Screen:setRotationMode(...)
    local result = original(self, ...)
    publishRotation()
    return result
end

publishRotation()
'''

_COMMON = f"""set -eu
patch={PATCH_PATH}
state={STATE_PATH}
if [ ! -d /mnt/us/koreader ]; then
    echo "KOReader installation not found at /mnt/us/koreader." >&2
    exit 1
fi
"""

def _receive_source(source: str) -> str:
    """Read Lua from stdin, rejecting an interrupted or incomplete upload."""
    byte_count = len(source.encode("utf-8"))
    return f'''cat > "$tmp"
[ "$(wc -c < "$tmp")" -eq {byte_count} ] || {{
    echo "Incomplete patch upload." >&2
    exit 1
}}
'''


_INSTALL = _COMMON + """mkdir -p "${patch%/*}"
tmp=$(mktemp "${patch%/*}/.tablet-rotation.XXXXXX")
trap 'rm -f "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
""" + _receive_source(LUA_SOURCE) + """if [ -e "$patch" ] || [ -L "$patch" ]; then
    if [ -f "$patch" ] && cmp -s "$tmp" "$patch"; then
        echo "Rotation patch already installed."
        exit 0
    fi
    echo "A different patch already exists at $patch. Refusing to overwrite it." >&2
    exit 1
fi
mv -f "$tmp" "$patch"
echo "Rotation patch installed."
"""

_REMOVE = _COMMON + """rm -f "$patch" "$state"
echo "Rotation patch removed (if present)."
"""


def change_rotation_patch(kindle: KindleConfig, install: bool) -> str:
    return _change_patch(kindle, install, _INSTALL, _REMOVE, "Rotation", source=LUA_SOURCE)


def _change_patch(kindle: KindleConfig, install: bool, install_command: str,
                  remove_command: str, label: str, *, source: str) -> str:
    """One short-lived SSH command; never start or stop a drawing session.

    Like the standalone OpenSSH installer, require a known, trusted host key.
    A verified OpenSSH connection can populate ~/.ssh/known_hosts first.
    """
    if not kindle.host or not kindle.username or not 1 <= kindle.port <= 65535:
        raise ValueError("Enter a Kindle host, username and valid SSH port.")
    client = paramiko.SSHClient()
    stage = "connecting to Kindle"
    action = "install" if install else "remove"
    try:
        configure_ssh_client(client, kindle)
        kwargs = ssh_connect_kwargs(kindle)
        kwargs.update(banner_timeout=10, auth_timeout=10, channel_timeout=10)
        client.connect(**kwargs)
        transport = client.get_transport()
        if transport is None:
            raise RuntimeError("SSH transport is not connected.")
        stage = "opening SSH channel"
        with transport.open_session(timeout=10) as channel:
            channel.settimeout(0.25)
            channel.set_combine_stderr(True)
            stage = "starting remote patch command"
            # Paramiko's exec acknowledgement can block independently of the
            # channel's I/O timeout. Close a stalled channel after ten seconds.
            timer = threading.Timer(10, channel.close)
            timer.daemon = True
            timer.start()
            try:
                channel.exec_command(install_command if install else remove_command)
            finally:
                timer.cancel()
            deadline = time.monotonic() + 10
            if install:
                stage = "uploading Lua source"
                payload = source.encode("utf-8")
                offset = 0
                while offset < len(payload):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Lua upload timed out")
                    try:
                        sent = channel.send(payload[offset:offset + 32768])
                    except socket.timeout:
                        continue
                    if not sent:
                        raise OSError("Lua upload channel closed")
                    offset += sent
                # EOF tells remote cat the source is complete.
                channel.shutdown_write()
            stage = "waiting for remote patch result"
            output = bytearray()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Remote patch command timed out")
                if channel.recv_ready():
                    chunk = channel.recv(4096)
                    output.extend(chunk[:max(0, 8192 - len(output))])
                    continue
                if channel.exit_status_ready():
                    break
                time.sleep(0.025)
            message = bytes(output).decode("utf-8", errors="replace").strip()
            status = channel.recv_exit_status()
            if status != 0:
                raise RuntimeError(message or f"Remote command failed (exit {status}).")
            return message or f"{label} patch {'installed' if install else 'removed'}."
    except Exception as exc:
        detail = str(exc).strip() or "no diagnostic supplied"
        raise RuntimeError(
            f"{label} patch {action} failed while {stage}: "
            f"{type(exc).__name__}: {detail}"
        ) from exc
    finally:
        client.close()
