import base64
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID
from cassandra import Unavailable, WriteTimeout, ReadTimeout, OperationTimedOut
from cassandra.cluster import NoHostAvailable
from confluent_kafka import Consumer
from fastapi import FastAPI
from fastapi.responses import Response, JSONResponse
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST
from app.codec import Codec, producer, deliver
from app.common import log, retry
from app.db import Store
from app.domain import handle, DomainError
from app.metrics import registry, Lag

REGISTRY, PROCESSED, DURATION, WRITE_ERRORS, IGNORED = registry()
TRANSIENT = (Unavailable, WriteTimeout, ReadTimeout, OperationTimedOut, NoHostAvailable)


class Worker:
    def __init__(self):
        self.stop = threading.Event()
        self.codec = Codec()
        self.store = Store()
        self.store.on_write_error = WRITE_ERRORS.inc
        self.sender = producer()
        self.client = Consumer(
            {
                "bootstrap.servers": "kafka:9092",
                "group.id": "warehouse-state-consumer",
                "enable.auto.commit": False,
                "enable.auto.offset.store": False,
                "auto.offset.reset": "earliest",
                "max.poll.interval.ms": 600000,
            }
        )
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def fault(self, msg, event):
        headers = dict(msg.headers() or [])
        if (
            os.getenv("FAULTS_ENABLED", "0") != "1"
            or headers.get("x-test-fault") != b"crash_after_batch"
        ):
            return
        result = self.store.execute(
            "UPDATE event_plans SET fault_fired=true WHERE event_id=%s IF fault_fired=false",
            (UUID(event["event_id"]),),
        ).one()
        if result["[applied]"]:
            log("injected_crash_after_batch", event_id=event["event_id"])
            os._exit(73)

    def dlq(self, msg, event, exc):
        payload = {
            "original_event": event,
            "original_bytes_base64": base64.b64encode(msg.value() or b"").decode(),
            "original_headers": [
                (k, base64.b64encode(v or b"").decode())
                for k, v in (msg.headers() or [])
            ],
            "error_reason": str(exc),
            "error_code": getattr(exc, "code", "VALIDATION_ERROR"),
            "failed_at": datetime.now(timezone.utc).isoformat(),
            "kafka_metadata": {
                "topic": msg.topic(),
                "partition": msg.partition(),
                "offset": msg.offset(),
                "key_base64": base64.b64encode(msg.key() or b"").decode(),
            },
        }
        deliver(
            self.sender,
            "warehouse-events-dlq",
            f"{msg.partition()}:{msg.offset()}",
            json.dumps(payload).encode(),
        )
        log(
            "event_dlq",
            event_id=event.get("event_id") if event else None,
            event_type=event.get("event_type") if event else None,
            error_code=payload["error_code"],
            partition=msg.partition(),
            offset=msg.offset(),
        )

    def process(self, msg):
        event = None
        try:
            try:
                event, version = self.codec.decode(msg.value())
            except Exception as exc:
                raise DomainError("SCHEMA_DECODE_ERROR", str(exc)) from exc
            if msg.key() != b"main":
                raise DomainError(
                    "INVALID_PARTITION_KEY", "warehouse_id main must use key main"
                )
            outcome = handle(
                self.store,
                event,
                version,
                msg.partition(),
                msg.offset(),
                lambda: self.fault(msg, event),
            )
            if outcome == "APPLIED":
                PROCESSED.labels(event["event_type"]).inc()
            else:
                IGNORED.labels(outcome).inc()
            log(
                "event_processed",
                event_id=event["event_id"],
                event_type=event["event_type"],
                schema_version=version,
                offset=msg.offset(),
                partition=msg.partition(),
                outcome=outcome,
            )
        except TRANSIENT:
            raise
        except (DomainError, ValueError, TypeError, KeyError) as exc:
            self.dlq(msg, event, exc)
        self.client.commit(message=msg, asynchronous=False)

    def run(self):
        self.client.subscribe(["warehouse-events"])
        try:
            while not self.stop.is_set():
                msg = self.client.poll(1)
                if msg is None:
                    continue
                if msg.error():
                    log("kafka_poll_error", error=str(msg.error()))
                    continue
                retries = 0
                while not self.stop.is_set():
                    started = time.monotonic()
                    try:
                        self.process(msg)
                        break
                    except Exception as exc:
                        retries += 1
                        log(
                            "processing_retry",
                            partition=msg.partition(),
                            offset=msg.offset(),
                            error=type(exc).__name__,
                            attempt=retries,
                        )
                        self.stop.wait(min(0.25 * 2 ** min(retries, 4), 3))
                    finally:
                        DURATION.observe(time.monotonic() - started)
        finally:
            self.client.close()

    def close(self):
        self.stop.set()
        self.thread.join(timeout=15)
        self.store.close()
        self.sender.flush(3)


@asynccontextmanager
async def lifespan(app):
    app.state.worker = retry(Worker)
    app.state.lag = Lag(REGISTRY)
    yield
    app.state.lag.close()
    app.state.worker.close()


app = FastAPI(title="Warehouse State Consumer", lifespan=lifespan)


@app.get("/health")
def health():
    worker = app.state.worker
    try:
        if not worker.thread.is_alive():
            raise RuntimeError("Consumer loop stopped")
        worker.sender.list_topics(timeout=2)
        worker.store.session.execute(
            "SELECT value FROM health_probe WHERE id='ready'", timeout=3
        ).one()
        return {"status": "ok", "kafka": True, "cassandra_quorum": True}
    except Exception:
        return JSONResponse(status_code=503, content={"status": "unavailable"})


@app.get("/metrics")
def metrics():
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@app.get("/inventory/products/{product_id}")
def by_product(product_id: str):
    return app.state.worker.store.total(product_id)


@app.get("/inventory/products/{product_id}/zones/{zone_id}")
def by_zone(product_id: str, zone_id: str):
    return app.state.worker.store.inventory(product_id, zone_id)


@app.get("/inventory/zones/{zone_id}")
def zone_contents(zone_id: str):
    return list(
        app.state.worker.store.execute(
            "SELECT * FROM inventory_by_zone WHERE zone_id=%s", (zone_id,)
        )
    )


@app.get("/orders/{order_id}")
def order(order_id: str):
    row = app.state.worker.store.one(
        "SELECT * FROM orders_by_id WHERE order_id=%s", (order_id,)
    )
    return row or JSONResponse(status_code=404, content={"error": "ORDER_NOT_FOUND"})


@app.get("/events/{event_id}")
def event_status(event_id: UUID):
    row = app.state.worker.store.one(
        "SELECT * FROM processed_events WHERE event_id=%s", (event_id,)
    )
    if row:
        plan = app.state.worker.store.get_plan(str(event_id))
        if plan and not plan["confirmed"]:
            return JSONResponse(status_code=202, content={"status": "APPLYING"})
        return row
    return JSONResponse(status_code=404, content={"error": "EVENT_NOT_PROCESSED"})
