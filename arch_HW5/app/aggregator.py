import os
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from fastapi import FastAPI, HTTPException
from app.analytics import recalculate, run_export, cycle
from app.common import pg, log


def scheduler(stop):
    interval = max(5, float(os.getenv("AGGREGATION_INTERVAL_SECONDS", "30")))
    while not stop.is_set():
        try:
            cycle()
        except Exception as exc:
            log("cycle_failed", error=type(exc).__name__)
        stop.wait(interval)


@asynccontextmanager
async def lifespan(app):
    stop = threading.Event()
    worker = None
    if os.getenv("SCHEDULER_ENABLED", "1") == "1":
        worker = threading.Thread(target=scheduler, args=(stop,), daemon=True)
        worker.start()
    yield
    stop.set()
    if worker:
        worker.join(timeout=5)


app = FastAPI(title="Aggregation Service", lifespan=lifespan)


def valid(day):
    if day > datetime.now(timezone.utc).date():
        raise HTTPException(400, "Date must not be in the future")


@app.get("/health")
def health():
    with pg() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/recalculate")
def manual(date: date):
    valid(date)
    try:
        return recalculate(date)
    except Exception as exc:
        log("aggregation_failed", date=date, error=type(exc).__name__)
        raise HTTPException(503, "Aggregation failed; safe to retry") from exc


@app.post("/export")
def manual_export(date: date):
    valid(date)
    try:
        return run_export(date)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(503, "Export failed; queued for retry") from exc
