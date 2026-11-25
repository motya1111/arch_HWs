import io
import json
import struct
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from uuid import UUID
import requests
from confluent_kafka import Producer
from fastapi import FastAPI, HTTPException
from fastavro import parse_schema, schemaless_writer, validate
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.common import log


class EventType(str, Enum):
    VIEW_STARTED = "VIEW_STARTED"
    VIEW_FINISHED = "VIEW_FINISHED"
    VIEW_PAUSED = "VIEW_PAUSED"
    VIEW_RESUMED = "VIEW_RESUMED"
    LIKED = "LIKED"
    SEARCHED = "SEARCHED"


class DeviceType(str, Enum):
    MOBILE = "MOBILE"
    DESKTOP = "DESKTOP"
    TV = "TV"
    TABLET = "TABLET"


class MovieEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: UUID
    user_id: str = Field(min_length=1, max_length=128)
    movie_id: str = Field(min_length=1, max_length=128)
    event_type: EventType
    timestamp: datetime
    device_type: DeviceType
    session_id: str = Field(min_length=1, max_length=128)
    progress_seconds: int | None = Field(default=None, ge=0, le=86400, strict=True)

    @field_validator("timestamp")
    @classmethod
    def utc(cls, value):
        if value.tzinfo is None:
            raise ValueError("timestamp must include timezone")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def progress(self):
        if self.event_type.value.startswith("VIEW_") and self.progress_seconds is None:
            raise ValueError("view events require progress_seconds")
        if self.event_type == EventType.VIEW_STARTED and self.progress_seconds != 0:
            raise ValueError("VIEW_STARTED requires progress_seconds=0")
        return self


class Publisher:
    def __init__(self):
        response = requests.get(
            "http://schema-registry:8081/subjects/movie-events-value/versions/latest",
            timeout=10,
        )
        response.raise_for_status()
        latest = response.json()
        local = json.loads(Path("schemas/movie-event-v1.avsc").read_text())
        if json.loads(latest["schema"]) != local:
            raise RuntimeError("Registry schema differs from local v1 contract")
        self.schema = parse_schema(local)
        self.schema_id = latest["id"]
        self.producer = Producer(
            {
                "bootstrap.servers": "kafka:9092",
                "enable.idempotence": True,
                "acks": "all",
                "retries": 5,
                "retry.backoff.ms": 200,
                "retry.backoff.max.ms": 2000,
                "delivery.timeout.ms": 10000,
                "request.timeout.ms": 3000,
            }
        )
        self.lock = threading.Lock()

    def send(self, event):
        record = event.model_dump(mode="json")
        record["timestamp"] = int(event.timestamp.timestamp() * 1000)
        validate(record, self.schema)
        output = io.BytesIO()
        output.write(struct.pack(">bI", 0, self.schema_id))
        schemaless_writer(output, self.schema, record)
        result = []
        with self.lock:
            self.producer.produce(
                "movie-events",
                key=event.user_id.encode(),
                value=output.getvalue(),
                on_delivery=lambda err, msg: result.append(err),
            )
            until = time.monotonic() + 12
            while not result and time.monotonic() < until:
                self.producer.poll(0.1)
        if not result or result[0] is not None:
            raise RuntimeError(
                "Kafka delivery failed or outcome unknown; retry with the same event_id"
            )
        log(
            "event_published",
            event_id=event.event_id,
            event_type=event.event_type.value,
            event_timestamp=event.timestamp,
            schema_id=self.schema_id,
        )
        return str(event.event_id)


@asynccontextmanager
async def lifespan(app):
    app.state.publisher = Publisher()
    yield
    app.state.publisher.producer.flush(5)


app = FastAPI(title="Movie Service", lifespan=lifespan)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/events", status_code=201)
def publish(event: MovieEvent):
    try:
        return {"event_id": app.state.publisher.send(event)}
    except Exception as exc:
        log("publication_failed", event_id=event.event_id, error=type(exc).__name__)
        raise HTTPException(
            503, "Kafka publication failed; reuse event_id when retrying"
        ) from exc
