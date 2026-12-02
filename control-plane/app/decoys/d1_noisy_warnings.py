"""D1: harmless warning lines on a healthy service."""

from app.faults.base import Injector
from app.scenarios.spec import NoisyWarnings


class NoisyWarningsInjector(Injector):
    kind = "d1_noisy_warnings"
    settings_model = NoisyWarnings  # the settings name the service
