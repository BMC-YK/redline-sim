"""F4: inventory answers /reserve and /stock slowly."""

from app.faults.base import FaultInjector
from app.scenarios.spec import SlowDependency


class SlowDependencyInjector(FaultInjector):
    kind = "f4_slow_dependency"
    service = "inventory"
    settings_model = SlowDependency
