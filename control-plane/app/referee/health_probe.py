"""Read-only checks implemented by the target integration."""

from typing import Protocol


class HealthProbe(Protocol):
    def recovered(self, run_id: int) -> bool:
        """Verify mitigation before any forced restoration."""
        ...

    def quiescent(self, run_id: int) -> bool:
        """Confirm no delayed target writes can still arrive."""
        ...

    def baseline(self, run_id: int) -> bool:
        """Verify service health and target settings are back at baseline."""
        ...
