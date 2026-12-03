"""F3: inventory leaks memory per request until it is killed, again and again."""

from app.faults.base import FaultInjector
from app.scenarios.spec import CrashLoop


class CrashLoopInjector(FaultInjector):
    kind = "f3_crash_loop"
    service = "inventory"
    fix = ("inventory", "disable_leak_and_restart")
    settings_model = CrashLoop
