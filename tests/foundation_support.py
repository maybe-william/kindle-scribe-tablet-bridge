"""Small test helpers based on the rebuilt public contracts."""
from src.config import Config
from src.calibration import DeviceCapabilities
from src.pen_handler import TabletHandler
from tests.recording_backend import RecordingBackend


def config_for():
    return Config()


def handler_for(config=None, capabilities=None):
    config = config or Config()
    backend = RecordingBackend()
    return TabletHandler(config, backend, capabilities or DeviceCapabilities.from_config(config.tablet)), backend
