import logging
import signal
import time
from datetime import date, datetime, timedelta
from secrets import token_hex

from fastapi import HTTPException

import backup
import db
import log_sender
import reviews
import server_log
from workouts import remove_duplicates
from zepp_sync import ZONE, import_chart_range, import_recovery, import_steps

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("zepp.scheduler")
INTERVAL_SECONDS = 10 * 60


def _timeout(_signal, _frame):
    raise TimeoutError("Zepp sync exceeded its time limit")


def _where(exc):
    return {"facts": {"error": server_log.fault(exc)}}


def sync_day(day: date) -> None:
    for operation, call in (
        ("recovery", lambda: import_recovery(day, ZONE.key)),
        ("steps", lambda: import_steps(day)),
        ("charts", lambda: import_chart_range(day, day)),
    ):
        server_log.trace.set(token_hex(4))
        try:
            signal.alarm(120)
            result = call()
            result.pop("steps", None)  # counts of records are fine to log, the user's own figures are not
            logger.info("Zepp %s sync completed for %s: %s", operation, day, result)
        except HTTPException as exc:
            logger.error("Zepp %s sync failed for %s (HTTP %s): %s", operation, day, exc.status_code, exc.detail)
        except Exception as exc:
            logger.error("Zepp %s sync failed for %s (%s)", operation, day, type(exc).__name__, extra=_where(exc))
        finally:
            signal.alarm(0)


def run() -> None:
    signal.signal(signal.SIGALRM, _timeout)
    last_day = last_backup = None
    while True:
        started = time.monotonic()
        today = datetime.now(ZONE).date()
        if last_day != today:
            # Re-import yesterday's recovery to catch sleep finalized after midnight.
            sync_day(today - timedelta(days=1))
            try:
                signal.alarm(120)
                logger.info("Zepp 30-day chart sync: %s", import_chart_range(today - timedelta(days=30), today))
            except Exception as exc:
                logger.error("Zepp 30-day chart sync failed (%s)", type(exc).__name__, extra=_where(exc))
            finally:
                signal.alarm(0)
            try:
                with db.engine.begin() as conn:
                    db.lock(conn)
                    logger.info("Duplicate workouts merged: %s", remove_duplicates(conn))
            except Exception as exc:
                logger.error("Duplicate cleanup failed (%s)", type(exc).__name__, extra=_where(exc))
            last_day = today
        sync_day(today)
        try:
            signal.alarm(300)
            reviews.catch_up()
        except Exception as exc:
            logger.error("Reviews failed (%s)", type(exc).__name__, extra=_where(exc))
        finally:
            signal.alarm(0)
        if last_backup != today:  # tried again in 10 minutes if it fails
            try:
                signal.alarm(120)
                if counts := backup.upload():
                    logger.info("Backup stored: %s", counts)
                last_backup = today
            except Exception as exc:
                logger.error("Backup failed (%s)", type(exc).__name__, extra=_where(exc))
            finally:
                signal.alarm(0)
        time.sleep(max(0, INTERVAL_SECONDS - (time.monotonic() - started)))


if __name__ == "__main__":
    server_log.start("sync")
    log_sender.start()
    run()
