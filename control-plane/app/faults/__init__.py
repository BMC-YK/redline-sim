"""One injector per fault (T-4, T-5), by kind."""

from app.faults.base import FaultInjector
from app.faults.f1_db_failure import DatabaseFailureInjector
from app.faults.f2_bad_deploy import BadDeployInjector
from app.faults.f3_crash_loop import CrashLoopInjector
from app.faults.f4_slow_dependency import SlowDependencyInjector
from app.faults.f5_cache_outage import CacheOutageInjector

FAULT_INJECTORS: dict[str, FaultInjector] = {
    injector.kind: injector
    for injector in (
        DatabaseFailureInjector(),
        BadDeployInjector(),
        CrashLoopInjector(),
        SlowDependencyInjector(),
        CacheOutageInjector(),
    )
}
