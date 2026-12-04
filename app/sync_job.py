"""Entry point for the scheduled sync (an Azure Container Apps job on a cron).

Run locally with:  python -m app.sync_job
Exits non-zero on failure so the job shows as failed and the alert fires.
"""
import sys

from app.db import SessionLocal, init_db
from app.main import get_source
from app.sync import sync_deals
from app.tracing import new_trace_id, setup_logging, trace_id_var


def main() -> int:
    setup_logging()
    init_db()
    trace_id_var.set(new_trace_id())
    with SessionLocal() as session:
        try:
            sync_deals(session, get_source())
        except Exception:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
