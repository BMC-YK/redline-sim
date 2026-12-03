"""D2: a deploy record on a service the fault does not touch."""

from app.faults.base import Injector
from app.scenarios.spec import InnocentDeploy


class InnocentDeployInjector(Injector):
    kind = "d2_innocent_deploy"
    settings_model = InnocentDeploy  # the settings name the service
