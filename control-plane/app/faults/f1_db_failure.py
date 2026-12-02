"""F1: shrink the orders database pool to one held connection."""

from app.faults.base import FaultInjector
from app.scenarios.spec import DatabaseFailure


class DatabaseFailureInjector(FaultInjector):
    kind = "f1_db_failure"
    service = "orders"
    settings_model = DatabaseFailure
