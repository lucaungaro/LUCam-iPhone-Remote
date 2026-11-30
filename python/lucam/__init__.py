"""Remote control for iPhones running the Blackmagic Camera app (REST API)."""

__version__ = '1.2'

from .api import ApiError, CameraClient, probe
from .manager import CameraManager, PARAMS

__all__ = ['ApiError', 'CameraClient', 'CameraManager', 'PARAMS', 'probe', '__version__']
