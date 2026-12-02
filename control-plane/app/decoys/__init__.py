"""One injector per decoy (T-7), by kind. D4 needs the registry alerts read from."""

from app.decoys.d1_noisy_warnings import NoisyWarningsInjector
from app.decoys.d2_innocent_deploy import InnocentDeployInjector
from app.decoys.d3_slow_side_endpoint import SlowSideEndpointInjector
from app.decoys.d4_misleading_alert import MisleadingAlertInjector
from app.decoys.registry import DecoyRegistry
from app.faults.base import Injector


def decoy_injectors(registry: DecoyRegistry) -> dict[str, Injector]:
    injectors: list[Injector] = [
        NoisyWarningsInjector(),
        InnocentDeployInjector(),
        SlowSideEndpointInjector(),
        MisleadingAlertInjector(registry),
    ]
    return {injector.kind: injector for injector in injectors}
