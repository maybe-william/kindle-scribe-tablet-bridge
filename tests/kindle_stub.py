"""Loopback-only Scribe emulator. No commands are executed on the host.

The wire format is defined independently of the production parser so changes
in that parser cannot silently change the expected input of the tests.
"""
from __future__ import annotations

import argparse
import queue
import re
import socket
import struct
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path

HOST = "127.0.0.1"
USER = "root"
PASSWORD = "kindle-test-only"
DEVICE = "/dev/input/event2"
# Linux 32-bit little-endian input_event ABI.
EVENT = struct.Struct("<IIHHi")
CAPS = {"00": (0, 15725), "01": (0, 20966), "18": (0, 4095),
        "1a": (-90, 90), "1b": (-90, 90)}
DEVICES = b"event0:gpio-keys\nevent1:touchscreen\nevent2:Wacom Digitizer\n"
EOF = object()
KO_READER_ROTATION_READ = (
    'test -f /mnt/us/koreader/patches/2-tablet-rotation.lua && '
    'cat /tmp/koreader-rotation'
)


@dataclass(frozen=True)
class Pen:
    x: int = 0
    y: int = 0
    pressure: int = 0
    tilt_x: int = 0
    tilt_y: int = 0
    distance: int = 0
    in_range: bool = False
    touching: bool = False
    button1: bool = False
    button2: bool = False
    eraser: bool = False


class Digitizer:
    """Generate realistic delta reports, with deterministic device timestamps."""
    def __init__(self, period_us=8333):
        if period_us <= 0:
            raise ValueError("period_us must be positive")
        self.state = Pen()
        self.timestamp_us = 0
        self.period_us = period_us

    def report(self, **changes):
        old = self.state
        new = replace(old, **changes)
        for name, lo, hi in (("x", 0, 15725), ("y", 0, 20966),
                             ("pressure", 0, 4095), ("tilt_x", -90, 90),
                             ("tilt_y", -90, 90), ("distance", 0, 255)):
            if not lo <= getattr(new, name) <= hi:
                raise ValueError(f"{name} outside simulated range")
        if (new.touching or new.button1 or new.button2 or new.eraser) and not new.in_range:
            raise ValueError("tool must be in proximity")
        if not new.touching and new.pressure:
            raise ValueError("hover must have zero pressure")
        sec, usec = divmod(self.timestamp_us, 1_000_000)
        records = []

        def emit(kind, code, value):
            records.append(EVENT.pack(sec, usec, kind, code, int(value)))

        old_tool = (0x141 if old.eraser else 0x140) if old.in_range else None
        new_tool = (0x141 if new.eraser else 0x140) if new.in_range else None
        if old_tool != new_tool and old_tool is not None:
            emit(1, old_tool, 0)
        if old_tool != new_tool and new_tool is not None:
            emit(1, new_tool, 1)
        for name, code in (("x", 0), ("y", 1), ("pressure", 0x18),
                           ("distance", 0x19), ("tilt_x", 0x1a), ("tilt_y", 0x1b)):
            if getattr(old, name) != getattr(new, name):
                emit(3, code, getattr(new, name))
        for name, code in (("touching", 0x14a), ("button1", 0x14b), ("button2", 0x14c)):
            if getattr(old, name) != getattr(new, name):
                emit(1, code, getattr(new, name))
        emit(0, 0, 0)
        self.state = new
        self.timestamp_us += self.period_us
        return b"".join(records)

    def stroke(self, steps=12):
        """One hover, press, variable-pressure drag, release and proximity exit."""
        if not 1 <= steps <= 147:
            raise ValueError("steps must be between 1 and 147")
        yield self.report(in_range=True, x=1000, y=2000, distance=10)
        yield self.report(touching=True, pressure=400, distance=0)
        for i in range(1, steps + 1):
            yield self.report(x=1000 + 100 * i, y=2000 + 60 * i,
                              pressure=400 + (i * 137) % 3000, tilt_x=-12, tilt_y=17)
        yield self.report(touching=False, pressure=0, distance=10)
        yield self.report(in_range=False, distance=0)


def fragments(data, sizes):
    """Cycle a positive chunk pattern; TCP/SSH may still merge/split writes."""
    sizes = tuple(sizes)
    if not sizes or any(n <= 0 for n in sizes):
        raise ValueError("fragment sizes must be positive")
    offset = index = 0
    while offset < len(data):
        size = sizes[index % len(sizes)]
        yield data[offset:offset + size]
        offset += size
        index += 1


def route_command(command):
    """Return (stream?, response, exit status). Reject unknown commands.

    Match the remote command vocabulary, not arbitrary shell syntax. The
    command is never evaluated, even for malformed or hostile input.
    """
    command = " ".join(command.split())
    if re.fullmatch(r'for entry in /sys/class/input/event\*; do .* done', command):
        return False, DEVICES, 0
    if command == KO_READER_ROTATION_READ:
        return False, b'', 1  # Instance supplies real simulated rotation.
    if (command.startswith('for axis in 00 01 18 1a 1b; do ')
            and '/sys/class/input/event2/device/abs_$axis' in command
            and command.endswith('done')):
        # Model the raw sysfs bounds; absent axes are allowed.
        return False, ''.join(f'{axis}:{lo} {hi}\n'
                              for axis, (lo, hi) in CAPS.items()).encode(), 0
    if command == f'cat {DEVICE}':
        return True, b'', 0
    return False, b'Unsupported emulator command\n', 127


class KindleStub:
    """Real SSH endpoint, one active digitizer stream per emulator.

    A scenario producer waits for subscription then sends bytes explicitly.
    Bind only to loopback, use an ephemeral host key, and never open a shell.
    """
    def __init__(self, port=0, *, koreader_angle=None, screen_ready=True, patches=None, max_exec_bytes=None):
        self.port = port
        self.koreader_angle = koreader_angle
        self.screen_ready = screen_ready
        self.max_exec_bytes = max_exec_bytes
        self._patches = dict(patches or {})
        self._screen_owner = None
        self._latest_frame = None
        self._frame_count = 0
        self._latest_regions = None
        self._region_count = 0
        self._renewals = 0
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._lock = threading.Lock()
        self._stream = None
        self._outbox = None
        self._listener = None
        self._transports = []
        self._workers = []
        self._acceptor = None
        self._commands = []
        self._errors = []

    @property
    def commands(self):
        with self._lock:
            return tuple(self._commands)

    @property
    def errors(self):
        with self._lock:
            return tuple(self._errors)

    def __enter__(self):
        import paramiko
        if self._listener is not None or self._stop.is_set():
            raise RuntimeError("emulator instances are single-use")
        self._key = paramiko.RSAKey.generate(2048)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._listener.bind((HOST, self.port))
            self._listener.listen(4)
            self._listener.settimeout(0.1)
            self.port = self._listener.getsockname()[1]
            self._acceptor = threading.Thread(target=self._accept, daemon=True)
            self._acceptor.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_):
        self.close()

    def _spawn(self, target, *args):
        with self._lock:
            if self._stop.is_set():
                return False
            thread = threading.Thread(target=target, args=args, daemon=True)
            self._workers.append(thread)
            thread.start()
            return True

    def _accept(self):
        while not self._stop.is_set():
            try:
                client, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            if not self._spawn(self._serve, client):
                client.close()

    def _serve(self, client):
        import paramiko
        stub = self

        class Server(paramiko.ServerInterface):
            def get_allowed_auths(self, username):
                return 'password'

            def check_auth_password(self, username, password):
                if (username, password) == (USER, PASSWORD):
                    return paramiko.AUTH_SUCCESSFUL
                return paramiko.AUTH_FAILED

            def check_channel_request(self, kind, chanid):
                if kind == 'session':
                    return paramiko.OPEN_SUCCEEDED
                return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

            def check_channel_exec_request(self, channel, command):
                if stub.max_exec_bytes is not None and len(command) > stub.max_exec_bytes:
                    return False
                return stub._spawn(stub._execute, channel, command.decode('utf-8', 'replace'))

        transport = paramiko.Transport(client)
        with self._lock:
            if self._stop.is_set():
                transport.close()
                return
            self._transports.append(transport)
        try:
            transport.add_server_key(self._key)
            transport.start_server(server=Server())
            # Drain Paramiko's accept queue; exec workers own the active channels.
            channels = []
            while transport.is_active() and not self._stop.is_set():
                channel = transport.accept(0.1)
                if channel is not None:
                    channels.append(channel)
                channels = [ch for ch in channels if not ch.closed]
        except (OSError, paramiko.SSHException, EOFError):
            # An interrupted SSH connection is a normal simulation scenario.
            pass
        finally:
            transport.close()
            client.close()
            with self._lock:
                self._transports.remove(transport)

    def screen_snapshot(self):
        """Model the remote screen's ownership and one published frame slot."""
        with self._lock:
            return self._screen_owner, self._latest_frame, self._frame_count, self._renewals

    def region_snapshot(self):
        with self._lock:
            return self._latest_regions, self._region_count

    def _patch_command(self, channel, command):
        # Two exact patch paths, fixed command vocabulary, no shell evaluation.
        if command == "cat /tmp/koreader-tablet-screen-ready":
            with self._lock:
                return (b"d" * 32 + b"\n", 0) if self.screen_ready else (b"not ready", 1)
        match = re.match(r"set -eu\npatch=(/mnt/us/koreader/patches/2-tablet-(?:rotation|screen)\.lua)\n", command)
        if not match:
            return None
        path = match.group(1)
        with self._lock:
            if "printf 'present\\n'" in command:
                if path not in self._patches:
                    return b"missing\n", 0
                return b"present\n" + self._patches[path].encode(), 0
        if 'cat > "$tmp"\n' in command:
            expected = re.search(r'wc -c < "\$tmp"\)" -eq ([0-9]+)', command)
            if not expected:
                return b"Missing upload size", 1
            payload = bytearray()
            while True:
                chunk = channel.recv(32768)
                if not chunk:
                    break
                payload.extend(chunk)
                if len(payload) > 65536:
                    return b"Patch upload too large", 1
            if len(payload) != int(expected.group(1)):
                return b"Incomplete patch upload", 1
            source = payload.decode("utf-8")
            with self._lock:
                if path in self._patches and self._patches[path] != source:
                    return b"Different patch already exists", 1
                self._patches[path] = source
                return b"Patch installed\n", 0
        return b"Unsupported patch command", 127

    def _screen_command(self, channel, command):
        # Match the screen protocol's vocabulary; do not execute supplied shell.
        if command.startswith("set -eu\nrequest=/tmp/koreader-tablet-screen-request\n"):
            match = re.search(r"^token=([0-9a-f]{32})$", command, re.M)
            if not match:
                return b"Invalid token", 1
            token = match.group(1)
            with self._lock:
                if "Another KOReader screen session is active." in command:
                    if not self.screen_ready or self._screen_owner is not None:
                        return b"KOReader screen unavailable", 1
                    self._screen_owner = token
                    self._latest_frame = None
                    self._latest_regions = None
                elif "KOReader has not acknowledged screen restoration." in command:
                    if self._screen_owner == token:
                        self._screen_owner = None
                        self._latest_frame = None
                        self._latest_regions = None
                elif 'read -r owner instance expiry' in command:
                    if not self.screen_ready or self._screen_owner != token:
                        return b"Lease lost", 1
                    self._renewals += 1
                else:
                    return b"Unknown lease command", 127
            return b"", 0
        match = re.match(r"set -eu\numask 077\nframe='/tmp/koreader-tablet-screen-frame-([0-9a-f]{32})(\.regions)?'", command)
        if match:
            token = match.group(1)
            with self._lock:
                if token != self._screen_owner:
                    return b"No active screen", 1
            payload = bytearray()
            while True:
                data = channel.recv(32768)
                if not data:
                    break
                payload.extend(data)
                if len(payload) > 650000:
                    return b"Frame too large", 1
            if match.group(2):
                try:
                    header, remaining = bytes(payload).split(b"\n", 1)
                    serial, base, angle, gw, gh, count = header.split()
                    gw, gh, count = map(int, (gw, gh, count))
                    assert re.fullmatch(rb"[0-9a-f]{32}", serial)
                    assert re.fullmatch(rb"[0-9a-f]{32}", base)
                    assert angle in (b"0", b"90", b"180", b"270")
                    assert 1 <= gw <= 800 and 1 <= gh <= 800 and 1 <= count <= 3
                    last = 0
                    for _ in range(count):
                        info, remaining = remaining.split(b"\n", 1)
                        seq, x, y, w, h = map(int, info.split())
                        assert seq > last and 0 <= x and 0 <= y
                        assert 1 <= w <= 100 and 1 <= h <= 100 and x+w <= gw and y+h <= gh
                        assert len(remaining) >= w*h
                        remaining = remaining[w*h:]
                        last = seq
                    assert not remaining
                except (ValueError, AssertionError):
                    return b"Invalid regional bundle", 1
                with self._lock:
                    if token != self._screen_owner or not self._latest_frame or base != self._latest_frame[:32]:
                        return b"Region lacks current full frame", 1
                    self._latest_regions = bytes(payload)
                    self._region_count += 1
                return b"", 0
            header, sep, pixels = payload.partition(b"\n")
            fields = header.split()
            if (not sep or len(fields) != 4 or not re.fullmatch(rb"[0-9a-f]{32}", fields[0])
                    or fields[1] not in (b"0", b"90", b"180", b"270")):
                return b"Invalid frame", 1
            try:
                w, h = int(fields[2]), int(fields[3])
            except ValueError:
                return b"Invalid frame", 1
            if not (1 <= w <= 800 and 1 <= h <= 800 and len(pixels) == w*h):
                return b"Invalid frame", 1
            with self._lock:
                if token != self._screen_owner:
                    return b"Lease lost", 1
                self._latest_frame = bytes(payload)
                self._latest_regions = None
                self._frame_count += 1
            return b"", 0
        clear = re.match(r"rm -f '/tmp/koreader-tablet-screen-frame-([0-9a-f]{32})'", command)
        if clear:
            with self._lock:
                if clear.group(1) == self._screen_owner:
                    self._latest_frame = None
                    self._latest_regions = None
            return b"", 0
        return None

    def _execute(self, channel, command):
        with self._lock:
            self._commands.append(command)
        stream, response, status = route_command(command)
        if command == KO_READER_ROTATION_READ:
            with self._lock:
                angle = self.koreader_angle
            if angle is not None:
                response, status = f'{angle}\n'.encode(), 0
            else:
                response, status = b'Rotation publisher unavailable\n', 1
        outbox = None
        try:
            channel.settimeout(2)
            screen = self._screen_command(channel, command)
            result = screen if screen is not None else self._patch_command(channel, command)
            if result is not None:
                stream = False
                response, status = result
            if stream:
                with self._lock:
                    if self._stream is not None:
                        status, response = 1, b'Digitizer already subscribed\n'
                    else:
                        self._stream = channel
                        outbox = self._outbox = queue.Queue()
                        self._ready.set()
                if outbox is not None:
                    while not self._stop.is_set() and not channel.closed:
                        try:
                            item = outbox.get(timeout=0.1)
                        except queue.Empty:
                            continue
                        if item is EOF:
                            break
                        channel.sendall(item)
            if response:
                (channel.sendall if status == 0 else channel.sendall_stderr)(response)
            if not channel.closed:
                channel.send_exit_status(status)
                channel.shutdown_write()
                # Do not immediately close a short-lived exec channel: the
                # transport thread must finish acknowledging the exec request.
                self._stop.wait(0.25)
        except (OSError, EOFError):
            pass
        except Exception as exc:
            if not self._stop.is_set():
                with self._lock:
                    self._errors.append(repr(exc))
        finally:
            try:
                # Peer may disconnect between close's state check and EOF send.
                channel.close()
            except (OSError, EOFError):
                pass
            finally:
                if outbox is not None:
                    with self._lock:
                        if self._outbox is outbox:
                            self._stream = self._outbox = None
                            self._ready.clear()

    def write_known_hosts(self, path):
        """Trust this ephemeral test server explicitly, never disable checking."""
        if self._listener is None:
            raise RuntimeError("Start the emulator before exporting its host key")
        host = f"[{HOST}]:{self.port}" if self.port != 22 else HOST
        path.write_text(f"{host} {self._key.get_name()} {self._key.get_base64()}\n")

    def set_rotation(self, angle):
        with self._lock:
            self.koreader_angle = angle

    def wait_for_stream(self, timeout=5):
        if not self._ready.wait(timeout):
            raise TimeoutError("no digitizer subscription")

    def send(self, data, *, chunk_sizes=None, delay=0):
        """Schedule wire writes; delay is seconds between enqueued chunks."""
        with self._lock:
            outbox = self._outbox
        if outbox is None:
            raise RuntimeError("no active digitizer subscription")
        for chunk in (fragments(data, chunk_sizes) if chunk_sizes is not None else (data,)):
            outbox.put(bytes(chunk))
            if delay:
                time.sleep(delay)

    def end_stream(self):
        with self._lock:
            if self._outbox is not None:
                self._outbox.put(EOF)

    def disconnect(self):
        """Simulate connection loss, not a normal pen-up."""
        with self._lock:
            transports = tuple(self._transports)
        for transport in transports:
            transport.close()

    def close(self):
        self._stop.set()
        if self._listener is not None:
            self._listener.close()
        self.end_stream()
        self.disconnect()
        if self._acceptor is not None:
            self._acceptor.join(3)
        with self._lock:
            workers = tuple(self._workers)
        for worker in workers:
            worker.join(3)
        if any(worker.is_alive() for worker in workers):
            raise RuntimeError("emulator worker failed to stop")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=2222)
    parser.add_argument('--interval', type=float, default=0.025,
                        help='seconds between digitizer reports')
    parser.add_argument('--known-hosts', type=Path, help='write the ephemeral test host key')
    parser.add_argument('--burst', action='store_true', help='send whole strokes as one write')
    args = parser.parse_args()
    if args.interval < 0:
        parser.error('--interval must be nonnegative')
    with KindleStub(args.port, koreader_angle=0) as stub:
        if args.known_hosts:
            stub.write_known_hosts(args.known_hosts)
        print(f'Simulated Kindle: {HOST}:{stub.port}, user={USER}, password={PASSWORD}', flush=True)
        print('Waiting for digitizer subscription; Ctrl+C to exit.', flush=True)
        digitizer = Digitizer()
        try:
            while True:
                try:
                    stub.wait_for_stream(timeout=0.5)
                except TimeoutError:
                    continue
                reports = list(digitizer.stroke())
                try:
                    if args.burst:
                        stub.send(b''.join(reports))
                    else:
                        for report in reports:
                            stub.send(report)
                            time.sleep(args.interval)
                except RuntimeError:
                    continue  # client disconnected during the demo
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass


if __name__ == '__main__':
    main()
