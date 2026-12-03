"""Read-only checks implemented by the target integration."""

from typing import Protocol, TypedDict


class ServiceHealth(TypedDict):
    status: str  # "ok", "degraded" (a dependency is down) or "unreachable"
    dependencies: dict[str, bool]
    at_baseline: bool  # no injections or fixes left, and on the baseline version


class HealthReport(TypedDict):
    """The post-run health check (US-16), stored on the run's referee record."""

    checked_at: str  # ISO 8601, UTC
    healthy: bool  # every service ok and at baseline
    services: dict[str, ServiceHealth]


class HealthProbe(Protocol):
    def recovered(self, run_id: int) -> bool:
        """Verify mitigation before any forced restoration."""
        ...

    def quiescent(self, run_id: int) -> bool:
        """Confirm no delayed target writes can still arrive."""
        ...

    def baseline(self, run_id: int | None) -> HealthReport:
        """Check service health and target settings are back at baseline (run_id is None
        for an environment reset with no run)."""
        ...
