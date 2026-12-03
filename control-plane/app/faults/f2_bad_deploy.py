"""F2: deploy a broken storefront config version (orders calls go to a closed port)."""

from app.faults.base import FaultInjector, TargetStates
from app.scenarios.spec import BadDeploy

BROKEN_VERSION = "broken"


class BadDeployInjector(FaultInjector):
    kind = "f2_bad_deploy"
    service = "storefront"
    fix = ("storefront", "rollback_deployment")
    settings_model = BadDeploy

    def in_effect(self, states: TargetStates) -> bool:
        # The storefront reads its version, not the fix: a rollback, or an undo that rolls
        # forward again, shows up as the version it serves.
        return states["storefront"].get("config_version") == BROKEN_VERSION
