"""One KOReader SSH session with ordered, cancellable digitizer delivery.

The SSH client is owned by the session controller. Reader and rotation workers
only publish data; one dispatcher invokes all pen/control callbacks.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging
from pathlib import Path
import queue
import re
import socket
import threading
import time

import paramiko

from .calibration import DeviceCapabilities
from .config import Config, KindleConfig, validate_config, validate_connection, validate_device
from .dispatch import DispatchQueue, same_idle_hover
from .events import ControlCode, EventParser, PenFrame


log = logging.getLogger(__name__)
CONNECT_TIMEOUT = 10.0
COMMAND_TIMEOUT = 5.0
READ_TIMEOUT = 0.2
ROTATION_PERIOD = 1.0
MAX_COMMAND_OUTPUT = 64 * 1024
QUEUE_WAIT = 0.5
JOIN_TIMEOUT = 6.0

# Only read the Linux input device metadata and KOReader-owned rotation file.
# No native daemon, shortcuts file, firmware service, or remote process kill.
DEVICE_LIST_COMMAND = '''
for entry in /sys/class/input/event*; do
    [ -r "$entry/device/name" ] || continue
    printf '%s:' "${entry##*/}"
    cat "$entry/device/name"
done
'''.strip()
ROTATION_READ_COMMAND = (
    'test -f /mnt/us/koreader/patches/2-tablet-rotation.lua && '
    'cat /tmp/koreader-rotation'
)
_AXIS_NAMES = {"00": "x", "01": "y", "18": "pressure", "1a": "tilt_x", "1b": "tilt_y"}


def ssh_connect_kwargs(kindle: KindleConfig) -> dict:
    """Explicit credential choice shared with the existing patch installer."""
    validate_connection(kindle)
    options = dict(hostname=kindle.host.strip(), port=kindle.port,
                   username=kindle.username.strip(), timeout=CONNECT_TIMEOUT,
                   banner_timeout=CONNECT_TIMEOUT, auth_timeout=CONNECT_TIMEOUT,
                   channel_timeout=CONNECT_TIMEOUT)
    if kindle.key_path:
        options.update(key_filename=str(Path(kindle.key_path).expanduser()),
                       allow_agent=False, look_for_keys=False)
        if kindle.key_passphrase:
            options["passphrase"] = kindle.key_passphrase
    elif kindle.password:
        options.update(password=kindle.password, allow_agent=False, look_for_keys=False)
    else:
        # No explicit credentials: use the user's normal SSH keys/agent.
        options.update(allow_agent=True, look_for_keys=True)
    return options


def configure_ssh_client(client, kindle: KindleConfig) -> None:
    """Never silently accept an unknown or changed host key."""
    client.load_system_host_keys()
    if kindle.known_hosts_path:
        client.load_host_keys(str(Path(kindle.known_hosts_path).expanduser()))
    client.set_missing_host_key_policy(paramiko.RejectPolicy())


def _capability_command(device):
    event = validate_device(device).rsplit("/", 1)[1]
    return f'''
for axis in 00 01 18 1a 1b; do
    axis_file="/sys/class/input/{event}/device/abs_$axis"
    if [ -r "$axis_file" ]; then
        printf '%s:' "$axis"
        cat "$axis_file"
    fi
done
'''.strip()


def parse_capabilities(response: str):
    """Accept two-value bounds or Linux absinfo's six integer fields."""
    result = {}
    for line in response.splitlines():
        axis, sep, raw = line.partition(":")
        name = _AXIS_NAMES.get(axis.strip().lower())
        if not sep or name is None:
            continue
        try:
            values = [int(part) for part in raw.replace(":", " ").split()]
        except ValueError:
            continue
        if len(values) == 2:
            result[name] = tuple(values)
        elif len(values) == 6:  # value, minimum, maximum, fuzz, flat, resolution
            result[name] = tuple(values[1:3])
    return result


class KindleConnector:
    """Single-use connector; start/stop belong to the controller thread.

    request_stop() cancels connector-owned I/O but leaves SSH alive so the
    session controller can restore the KOReader overlay before stop().
    A reported failure aborts delivery and releases digital pen state via the
    dispatcher-owned disconnect callback; queued frames are not replayed.
    """

    def __init__(self, config: Config, *, on_pen=None, on_control=None,
                 on_failure=None, queue_capacity=1024):
        self.config = config
        self.on_pen = on_pen
        self.on_control = on_control
        self.on_failure = on_failure
        self.pen_device = ""
        self.capabilities = None
        self.rotation = None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._channels = set()
        self._threads = []
        self._queue = DispatchQueue(queue_capacity)
        self._ssh = None
        self._state = "new"
        self._failure = None

    @property
    def ssh(self):
        """Shared authenticated client for controller-owned optional services."""
        if self._ssh is None:
            raise RuntimeError("Kindle SSH is not connected")
        return self._ssh

    @property
    def failure(self):
        with self._lock:
            return self._failure

    @property
    def closed(self):
        return self._state == "closed"

    def backlog(self):
        return self._queue.backlog()

    def connect(self):
        if self._state != "new" or self._cancel.is_set():
            raise RuntimeError("Connector instances are single-use")
        validate_config(self.config, require_host=True)
        client = paramiko.SSHClient()
        try:
            configure_ssh_client(client, self.config.kindle)
            client.connect(**ssh_connect_kwargs(self.config.kindle))
            transport = client.get_transport()
            if transport is None or not transport.is_active():
                raise RuntimeError("SSH transport is not active")
            try:
                transport.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except (AttributeError, OSError):
                log.debug("SSH TCP_NODELAY unavailable")
            self._ssh = client
            self._state = "connected"
        except BaseException:
            client.close()
            raise

    @contextmanager
    def _channel(self, command, timeout=COMMAND_TIMEOUT):
        if self._cancel.is_set():
            raise RuntimeError("Connector stopped")
        transport = self.ssh.get_transport()
        if transport is None or not transport.is_active():
            raise RuntimeError("SSH transport is not active")
        channel = transport.open_session(timeout=timeout)
        try:
            with self._lock:
                if self._cancel.is_set():
                    raise RuntimeError("Connector stopped")
                self._channels.add(channel)
            channel.settimeout(READ_TIMEOUT)
            # Bound the exec acknowledgement as well as subsequent reads.
            timer = threading.Timer(timeout, channel.close)
            timer.daemon = True
            timer.start()
            try:
                channel.exec_command(command)
            finally:
                timer.cancel()
            yield channel
        finally:
            try:
                channel.close()
            finally:
                with self._lock:
                    self._channels.discard(channel)

    def query(self, command):
        """Bounded controller-owned query for fixed, trusted remote commands."""
        with self._channel(command) as channel:
            deadline = time.monotonic() + COMMAND_TIMEOUT
            output = bytearray()
            errors = bytearray()
            while True:
                while channel.recv_ready():
                    output.extend(channel.recv(4096))
                    if len(output) > MAX_COMMAND_OUTPUT or time.monotonic() >= deadline:
                        raise RuntimeError("SSH command exceeded output/time limit")
                while channel.recv_stderr_ready():
                    errors.extend(channel.recv_stderr(4096))
                    if len(errors) > MAX_COMMAND_OUTPUT or time.monotonic() >= deadline:
                        raise RuntimeError("SSH command exceeded error/time limit")
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    status = channel.recv_exit_status()
                    if status != 0:
                        detail = errors.decode("utf-8", "replace").strip()
                        raise RuntimeError(f"Kindle command failed ({status}): {detail or 'no diagnostic'}")
                    return output.decode("utf-8", "replace")
                if time.monotonic() >= deadline or self._cancel.wait(0.02):
                    raise TimeoutError("Kindle command did not finish")

    def detect_devices(self) -> dict[str, str]:
        devices = {}
        for line in self.query(DEVICE_LIST_COMMAND).splitlines():
            name, sep, detail = line.partition(":")
            if sep and re.fullmatch(r"event[0-9]+", name) and detail.strip():
                devices[name] = detail.strip()
        return devices

    def auto_detect_pen_device(self) -> str:
        devices = self.detect_devices()
        matches = []
        for name, detail in devices.items():
            label = detail.casefold()
            if "wacom" in label or "digitizer" in label or re.search(r"\bpen\b", label):
                if not any(word in label for word in ("touchscreen", "finger", "touch screen")):
                    matches.append(f"/dev/input/{name}")
        if len(matches) != 1:
            raise RuntimeError("Cannot uniquely identify the Kindle pen digitizer; select an input device")
        return matches[0]

    def read_device_caps(self, device):
        return parse_capabilities(self.query(_capability_command(device)))

    def discover_capabilities(self, device):
        return DeviceCapabilities.from_config(self.config.tablet, self.read_device_caps(device))

    def read_rotation(self) -> int:
        try:
            value = self.query(ROTATION_READ_COMMAND).strip()
        except RuntimeError as exc:
            raise RuntimeError("KOReader rotation publisher unavailable; install its patch and restart KOReader") from exc
        if value not in ("0", "90", "180", "270"):
            raise RuntimeError("KOReader rotation is unavailable; restart KOReader with its rotation patch installed")
        # The calibration system uses the reverse angular convention.
        return (-int(value)) % 360

    def prepare_streaming(self):
        if self._state != "connected":
            raise RuntimeError("Connect before preparing the digitizer")
        device = (validate_device(self.config.pen_device) if self.config.pen_device
                  else self.auto_detect_pen_device())
        caps = self.discover_capabilities(device)
        initial = self.read_rotation()
        self.pen_device, self.capabilities, self.rotation = device, caps, initial
        self._state = "prepared"
        return caps

    def _enqueue(self, item):
        deadline = time.monotonic() + QUEUE_WAIT
        while not self._cancel.is_set():
            try:
                self._queue.put(item, timeout=0.05)
                return True
            except queue.Full:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Input queue remained full; ending the session rather than losing stroke edges")
        return False

    def start_streaming(self):
        if self._state != "prepared" or self._cancel.is_set():
            raise RuntimeError("Prepare the digitizer before streaming")
        if not callable(self.on_pen) or not callable(self.on_control):
            raise ValueError("Pen and control callbacks must be supplied before streaming")
        # Establish the latest initial orientation before any pen channel is opened.
        self.rotation = self.read_rotation()
        self._enqueue((ControlCode.CTRL_ROTATION, self.rotation))
        self._state = "streaming"
        try:
            for name, target in (("pen-dispatch", self._dispatch),
                                 ("pen-reader", self._read_pen),
                                 ("rotation-reader", self._read_rotations)):
                worker = threading.Thread(name=name, target=target, daemon=True)
                worker.start()
                self._threads.append(worker)
        except BaseException:
            self.request_stop()
            raise

    def _read_pen(self):
        parser = EventParser(self.config.event_bits)
        try:
            with self._channel(f"cat {self.pen_device}") as channel:
                while not self._cancel.is_set():
                    try:
                        data = channel.recv(16384)
                    except socket.timeout:
                        continue
                    if not data:
                        raise RuntimeError("Digitizer stream ended")
                    for frame in parser.feed(data):
                        if not self._enqueue(frame):
                            return
        except Exception as exc:
            self._fail(f"Digitizer: {exc}")

    def _read_rotations(self):
        invalid = 0
        while not self._cancel.wait(ROTATION_PERIOD):
            try:
                angle = self.read_rotation()
            except Exception as exc:
                # Reading a small overwritten file can race with a rotation.
                # A sustained failure is not silently ignored.
                invalid += 1
                if invalid >= 3:
                    self._fail(f"Rotation: {exc}")
                    return
                continue
            invalid = 0
            try:
                if angle != self.rotation and self._enqueue((ControlCode.CTRL_ROTATION, angle)):
                    self.rotation = angle
            except Exception as exc:
                self._fail(f"Rotation: {exc}")
                return

    def _dispatch(self):
        last = None
        pending = None
        try:
            while not self._cancel.is_set():
                try:
                    item = pending if pending is not None else self._queue.get(timeout=0.1)
                    pending = None
                except queue.Empty:
                    continue
                if isinstance(item, PenFrame):
                    # Preserve the first hover after any edge and every contact
                    # frame. Only collapse adjacent, identical-state idle hover.
                    if same_idle_hover(last, item):
                        while not self._cancel.is_set():
                            try:
                                following = self._queue.get_nowait()
                            except queue.Empty:
                                break
                            if isinstance(following, PenFrame) and same_idle_hover(item, following):
                                item = following
                            else:
                                pending = following
                                break
                    if not self._cancel.is_set():
                        self.on_pen(item)
                        last = item
                elif not self._cancel.is_set():
                    self.on_control(*item)
                    last = None
        except Exception as exc:
            self._fail(f"Input dispatcher: {exc}")
        finally:
            # Release is serialized with previous pen callbacks, never run by
            # the I/O worker or by the GUI/session-controller thread.
            try:
                self.on_control(ControlCode.CTRL_DISCONNECT, 0)
            except Exception as exc:
                self._fail(f"Input release: {exc}", during_stop=True)

    def _fail(self, reason, *, during_stop=False):
        with self._lock:
            if self._failure is not None or (self._cancel.is_set() and not during_stop):
                return
            self._failure = reason
        log.error("%s", reason)
        self.request_stop()
        if self.on_failure is not None:
            try:
                self.on_failure(reason)
            except Exception:
                log.exception("Failure callback raised")

    def request_stop(self):
        self._cancel.set()
        # Other authenticated channels (overlay/frame/lease) belong to the
        # session controller and remain usable until stop().
        with self._lock:
            channels = tuple(self._channels)
        for channel in channels:
            try:
                channel.close()
            except Exception:
                log.exception("Could not close digitizer channel")

    def stop(self):
        if self.closed:
            return
        self.request_stop()
        if self._ssh is not None:
            self._ssh.close()
            self._ssh = None
        deadline = time.monotonic() + JOIN_TIMEOUT
        for worker in self._threads:
            worker.join(max(0, deadline - time.monotonic()))
        if any(worker.is_alive() for worker in self._threads):
            raise TimeoutError("Digitizer workers did not stop")
        self._threads.clear()
        self._state = "closed"
