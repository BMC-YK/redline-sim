"""D3: a slow storefront endpoint outside the checkout path."""

from app.faults.base import Injector
from app.scenarios.spec import SlowSideEndpoint


class SlowSideEndpointInjector(Injector):
    kind = "d3_slow_side_endpoint"
    service = "storefront"
    settings_model = SlowSideEndpoint
