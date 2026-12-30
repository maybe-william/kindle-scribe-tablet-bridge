"""Public configuration, persistence and calibration contracts."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.calibration import Calibration, DeviceCapabilities
from src.config import Config, KindleConfig, TabletConfig, load_config, save_config, validate_config


class ConfigTests(unittest.TestCase):
    def test_default_preferences_are_valid_and_factory_instances_independent(self):
        first, second = Config(), Config()
        validate_config(first)
        first.tablet.pressure_curve = 2
        first.kindle.host = "scribe.local"
        self.assertEqual(second.tablet.pressure_curve, 0.7)
        self.assertEqual(second.kindle.host, "")

    def test_profile_round_trip_excludes_secrets_and_discovered_state(self):
        cfg = Config(KindleConfig(host="scribe.local", port=2222, username="root",
                                  key_path="~/.ssh/scribe", known_hosts_path="/tmp/known",
                                  password="secret", key_passphrase="another secret"),
                     TabletConfig(screen_region=(.1, .2, .7, .6), pressure_curve=1.2),
                     "/dev/input/event9", 64)
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "nested" / "profile.json"
            save_config(cfg, p)
            raw = p.read_text()
            self.assertNotIn("secret", raw)
            self.assertNotIn("password", raw)
            self.assertNotIn("key_passphrase", raw)
            expected = cfg
            expected.kindle.password = expected.kindle.key_passphrase = ""
            self.assertEqual(load_config(p), expected)

    def test_renamed_default_profile_preserves_old_preferences(self):
        with tempfile.TemporaryDirectory() as t:
            legacy = Path(t) / "old" / "config.json"
            current = Path(t) / "new" / "config.json"
            save_config(Config(KindleConfig(host="original")), legacy)
            with patch("src.config.CONFIG_PATH", current), patch("src.config._LEGACY_CONFIG_PATH", legacy):
                self.assertEqual(load_config(current).kindle.host, "original")
                self.assertEqual(load_config(Path(t) / "unrelated.json"), Config())
                save_config(Config(KindleConfig(host="updated")), current)
                self.assertEqual(load_config(current).kindle.host, "updated")
                self.assertEqual(load_config(legacy).kindle.host, "original")

    def test_bad_settings_are_rejected_without_overwriting_profile(self):
        invalid = [("pressure_curve", 0), ("pressure_curve", float("nan")),
                   ("pressure_floor", 1.1), ("kindle_max_x", False),
                   ("kindle_max_tilt", 1.5), ("enable_tilt", 1),
                   ("screen_region", [-.1, 0, 1, 1]), ("screen_region", [0, 0, 1, 2])]
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "profile.json"
            save_config(Config(), p)
            before = p.read_bytes()
            for name, value in invalid:
                with self.subTest(name=name, value=value):
                    cfg = Config()
                    setattr(cfg.tablet, name, value)
                    with self.assertRaises(ValueError):
                        save_config(cfg, p)
                    self.assertEqual(p.read_bytes(), before)
            for settings in (Config(pen_device="/dev/input/event2; echo bad"),
                             Config(event_bits=16), Config(KindleConfig(port=True))):
                with self.assertRaises(ValueError):
                    save_config(settings, p)

    def test_atomic_write_failure_preserves_profile(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "profile.json"
            save_config(Config(), p)
            before = p.read_bytes()
            with patch("src.config.os.replace", side_effect=OSError("write interrupted")):
                with self.assertRaises(OSError):
                    save_config(Config(KindleConfig(host="changed")), p)
            self.assertEqual(p.read_bytes(), before)
            self.assertEqual(list(Path(t).iterdir()), [p])

    def test_load_defaults_and_rejects_unknown_or_invalid_data(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "profile.json"
            self.assertEqual(load_config(p), Config())
            p.write_text(json.dumps({"tablet": {"screen_region": [0, 0, 1, 1]}}))
            self.assertEqual(load_config(p), Config())
            for data in ({"mode": "tcp"}, {"tablet": {"pressure_curve": 0}},
                         {"kindle": {"password": "secret"}}, {"tablet": 5}):
                p.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    load_config(p)


class CalibrationContractTests(unittest.TestCase):
    def test_ranges_and_all_rotations(self):
        tablet = TabletConfig(screen_region=(.1, .2, .8, .6))
        capabilities = DeviceCapabilities.from_config(
            tablet, {"x": (10, 1010), "y": (20, 2020), "pressure": (100, 500)})
        for angle in (0, 90, 180, 270):
            with self.subTest(angle=angle):
                cal = Calibration.build(tablet, capabilities, 1920, 1080, angle)
                a, b = cal.map_coords(10, 20), cal.map_coords(1010, 2020)
                self.assertAlmostEqual((a[0] + b[0]) / 2, 960)
                self.assertAlmostEqual((a[1] + b[1]) / 2, 540)
                self.assertEqual(cal.map_pressure(100, True), .05)
                self.assertEqual(cal.map_pressure(500), 1)
                self.assertAlmostEqual(cal.map_pressure(300), .5 ** .7)
        self.assertEqual(tablet.kindle_max_x, 15725)
