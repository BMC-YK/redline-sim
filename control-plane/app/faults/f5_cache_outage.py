"""F5: storefront loses its Redis cache (the client points at an address that never answers)."""

from app.faults.base import FaultInjector
from app.scenarios.spec import CacheOutage


class CacheOutageInjector(FaultInjector):
    kind = "f5_cache_outage"
    service = "storefront"
    fix = ("storefront", "restart_redis")
    settings_model = CacheOutage
