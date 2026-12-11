"""A sync walk's plan with its gap set given (desktop/p2p/sync_walk._Plan),
for the tests that call one peer's sync with the gaps they chose."""

from datetime import datetime, timezone

from desktop.p2p import sync_walk
from desktop.sync_client import Gaps


def fixed_plan(walk, core, bulk) -> "sync_walk._Plan":
    plan = sync_walk._Plan(walk, lambda _m: None)
    plan._gaps, plan.at = Gaps(core, bulk), datetime.now(timezone.utc)
    return plan
