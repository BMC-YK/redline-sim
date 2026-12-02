"""F2: deploy a broken storefront config version (orders calls go to a closed port)."""

from app.faults.base import FaultInjector
from app.scenarios.spec import BadDeploy


class BadDeployInjector(FaultInjector):
    kind = "f2_bad_deploy"
    service = "storefront"
    settings_model = BadDeploy
