import os

# Tests start runs through the app; skip the production lead-in before fault injection.
os.environ.setdefault("FAULT_LEAD_IN_SECONDS", "0")
os.environ.setdefault("RECOVERY_SETTLE_SECONDS", "0")
