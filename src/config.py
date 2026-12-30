"""Connection preferences and calibration settings, independent of the GUI."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
import json
import math
import os
from pathlib import Path
import re
import tempfile


CONFIG_PATH = Path.home() / ".config" / "kindle-scribe-tablet-bridge" / "config.json"
_LEGACY_CONFIG_PATH = Path.home() / ".config" / "scribetabletbridge" / "config.json"


@dataclass
class KindleConfig:
    host: str = ""
    port: int = 22
    username: str = "root"
    key_path: str = ""
    known_hosts_path: str = ""
    # Credentials are session inputs, not persisted preferences.
    password: str = field(default="", repr=False)
    key_passphrase: str = field(default="", repr=False)


@dataclass
class TabletConfig:
    # Fallback axis ranges; discovery is authoritative when available.
    kindle_max_x: int = 15725
    kindle_max_y: int = 20966
    kindle_max_pressure: int = 4095
    kindle_max_tilt: int = 90
    screen_region: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 1.0)
    pressure_curve: float = 0.7
    pressure_floor: float = 0.05
    enable_tilt: bool = True
    mirror_fps: int = 15


@dataclass
class Config:
    kindle: KindleConfig = field(default_factory=KindleConfig)
    tablet: TabletConfig = field(default_factory=TabletConfig)
    pen_device: str = ""  # Empty: discover on each connection.
    event_bits: int = 32  # Linux input_event ABI of the remote device.


def positive_int(value, name):
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def finite_number(value, name):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return value


def validate_tablet(tablet: TabletConfig) -> None:
    for name in ("kindle_max_x", "kindle_max_y", "kindle_max_pressure", "kindle_max_tilt"):
        positive_int(getattr(tablet, name), name)
    if finite_number(tablet.pressure_curve, "pressure_curve") <= 0:
        raise ValueError("pressure_curve must be greater than zero")
    if not 0 <= finite_number(tablet.pressure_floor, "pressure_floor") <= 1:
        raise ValueError("pressure_floor must be between zero and one")
    if type(tablet.enable_tilt) is not bool:
        raise ValueError("enable_tilt must be a boolean")
    if type(tablet.mirror_fps) is not int or not 1 <= tablet.mirror_fps <= 30:
        raise ValueError("mirror_fps must be an integer between 1 and 30")
    region = tablet.screen_region
    if not isinstance(region, (tuple, list)) or len(region) != 4:
        raise ValueError("screen_region must contain x, y, width and height")
    x, y, w, h = (finite_number(v, "screen_region") for v in region)
    if x < 0 or y < 0 or w <= 0 or h <= 0 or x + w > 1 + 1e-9 or y + h > 1 + 1e-9:
        raise ValueError("screen_region must lie within the primary display")


def validate_connection(kindle: KindleConfig, *, require_host=True) -> None:
    for name in ("host", "username", "key_path", "known_hosts_path", "password", "key_passphrase"):
        if not isinstance(getattr(kindle, name), str):
            raise ValueError(f"{name} must be text")
    if require_host and not kindle.host.strip():
        raise ValueError("Enter the Kindle SSH host")
    if not kindle.username.strip():
        raise ValueError("Enter the SSH username")
    if type(kindle.port) is not int or not 1 <= kindle.port <= 65535:
        raise ValueError("SSH port must be from 1 to 65535")


def validate_device(path: str) -> str:
    if not isinstance(path, str) or re.fullmatch(r"/dev/input/event[0-9]+", path) is None:
        raise ValueError("Digitizer path must be /dev/input/event followed by its number")
    return path


def validate_config(config: Config, *, require_host=False) -> None:
    validate_connection(config.kindle, require_host=require_host)
    validate_tablet(config.tablet)
    if config.pen_device != "":
        validate_device(config.pen_device)
    if type(config.event_bits) is not int or config.event_bits not in (32, 64):
        raise ValueError("event_bits must be 32 or 64")


def _decode_section(cls, value, *, excluded=()):
    if not isinstance(value, dict):
        raise ValueError(f"{cls.__name__} settings must be an object")
    allowed = {item.name for item in fields(cls)} - set(excluded)
    if unknown := set(value) - allowed:
        raise ValueError(f"Unsupported {cls.__name__} settings: {', '.join(sorted(unknown))}")
    return cls(**value)


def load_config(path: Path = CONFIG_PATH) -> Config:
    path = Path(path)
    if path == CONFIG_PATH and not path.exists() and _LEGACY_CONFIG_PATH.exists():
        # Read existing preferences once; future saves go to the new path.
        path = _LEGACY_CONFIG_PATH
    if not path.exists():
        return Config()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) - {"kindle", "tablet", "pen_device", "event_bits"}:
        raise ValueError("Invalid kindle-scribe-tablet-bridge configuration")
    kindle = _decode_section(KindleConfig, data.get("kindle", {}),
                             excluded=("password", "key_passphrase"))
    tablet = _decode_section(TabletConfig, data.get("tablet", {}))
    if isinstance(tablet.screen_region, list):
        tablet.screen_region = tuple(tablet.screen_region)
    config = Config(kindle, tablet, data.get("pen_device", ""), data.get("event_bits", 32))
    validate_config(config)
    return config


def save_config(config: Config, path: Path = CONFIG_PATH) -> None:
    """Replace a validated profile atomically, never writing authentication secrets."""
    validate_config(config)
    path = Path(path)
    payload = {
        "kindle": {name: getattr(config.kindle, name)
                   for name in ("host", "port", "username", "key_path", "known_hosts_path")},
        "tablet": {f.name: getattr(config.tablet, f.name) for f in fields(TabletConfig)},
        "pen_device": config.pen_device,
        "event_bits": config.event_bits,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".profile-", delete=False) as handle:
            temp_path = Path(handle.name)
            json.dump(payload, handle, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
