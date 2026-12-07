"""The scheduled sync worker.

    python -m app.worker            # every SYNC_INTERVAL_SECONDS, forever
    python -m app.worker --once     # one cycle, then exit (for a cron-style job)

Nightly reconciliation runs on the first cycle after 02:00 UTC each day.
In production this would be a scheduled container job (e.g. Azure Container Apps
job), with the per-source lock making it safe if two runs ever overlap.
"""
import argparse
import logging
import time

from app.config import settings
from app.cycle import run_cycle, run_reconcile
from app.db import get_databases
from app.tracing import new_trace_id, setup_logging, trace_id_var
from app.timeutil import utcnow

log = logging.getLogger(__name__)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    setup_logging()
    dbs = get_databases()
    last_reconcile_day = None
    while True:
        trace_id_var.set(new_trace_id())
        started = time.monotonic()
        try:
            run_cycle(dbs)
            now = utcnow()
            if now.hour >= 2 and last_reconcile_day != now.date():
                run_reconcile(dbs)
                last_reconcile_day = now.date()
        except Exception:
            log.exception("cycle crashed")
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(1.0, settings.sync_interval_seconds - (time.monotonic() - started)))


if __name__ == "__main__":
    raise SystemExit(main())
