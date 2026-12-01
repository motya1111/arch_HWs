import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID, uuid4
from fastapi import FastAPI, HTTPException, Header
from pydantic import BaseModel, Field, ConfigDict, field_validator
from app.codec import Codec, producer, deliver
from app.common import log


class Kind(str, Enum):
    PRODUCT_RECEIVED = "PRODUCT_RECEIVED"
    PRODUCT_SHIPPED = "PRODUCT_SHIPPED"
    PRODUCT_MOVED = "PRODUCT_MOVED"
    PRODUCT_RESERVED = "PRODUCT_RESERVED"
    PRODUCT_RELEASED = "PRODUCT_RELEASED"
    INVENTORY_COUNTED = "INVENTORY_COUNTED"
    ORDER_CREATED = "ORDER_CREATED"
    ORDER_COMPLETED = "ORDER_COMPLETED"


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=64)
    zone_id: str = Field(min_length=1, max_length=64)
    quantity: int = Field(strict=True)


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID = Field(default_factory=uuid4)
    warehouse_id: str = Field(default="main", pattern="^main$")
    event_type: Kind
    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    product_id: str | None = Field(default=None, max_length=64)
    zone_id: str | None = Field(default=None, max_length=64)
    from_zone_id: str | None = Field(default=None, max_length=64)
    to_zone_id: str | None = Field(default=None, max_length=64)
    order_id: str | None = Field(default=None, max_length=64)
    quantity: int | None = Field(default=None, strict=True)
    counted_quantity: int | None = Field(default=None, strict=True)
    items: list[Item] = Field(default_factory=list, max_length=20)
    supplier_id: str | None = Field(default=None, max_length=64)

    @field_validator("timestamp")
    @classmethod
    def aware(cls, value):
        if value.tzinfo is None:
            raise ValueError("timestamp must include timezone")
        return value.astimezone(timezone.utc)


@asynccontextmanager
async def lifespan(app):
    app.state.codec = Codec()
    app.state.sender = producer()
    app.state.lock = threading.Lock()
    yield
    app.state.sender.flush(3)


app = FastAPI(
    title="Smart Warehouse WMS",
    lifespan=lifespan,
    description="Structural validation at ingress; business rules are checked by consumer. Negative quantity is intentionally publishable for the DLQ scenario.",
)


@app.get("/health")
def health():
    try:
        app.state.sender.list_topics(timeout=2)
        return {"status": "ok"}
    except Exception as exc:
        raise HTTPException(503, "Kafka unavailable") from exc


@app.post("/events", status_code=201)
def publish(
    event: Event,
    schema_version: int = 2,
    x_test_fault: str | None = Header(default=None, include_in_schema=False),
):
    if schema_version not in (1, 2):
        raise HTTPException(400, "schema_version must be 1 or 2")
    if schema_version == 1 and event.supplier_id is not None:
        raise HTTPException(422, "supplier_id requires V2")
    record = event.model_dump(mode="json")
    try:
        payload = app.state.codec.encode(record, schema_version)
    except Exception as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        headers = []
        if (
            os.getenv("FAULTS_ENABLED", "0") == "1"
            and x_test_fault == "crash_after_batch"
        ):
            headers = [("x-test-fault", x_test_fault.encode())]
        with app.state.lock:
            msg = deliver(
                app.state.sender, "warehouse-events", b"main", payload, headers=headers
            )
        log(
            "event_published",
            event_id=event.event_id,
            event_type=event.event_type.value,
            schema_version=schema_version,
            partition=msg.partition(),
            offset=msg.offset(),
        )
        return {
            "event_id": str(event.event_id),
            "schema_version": schema_version,
            "partition": msg.partition(),
            "offset": msg.offset(),
        }
    except Exception as exc:
        log("publication_failed", event_id=event.event_id, error=type(exc).__name__)
        raise HTTPException(
            503, "Publication failed or unknown; reuse event_id"
        ) from exc
