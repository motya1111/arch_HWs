import io
import json
import struct
from pathlib import Path
from datetime import datetime, timezone
from uuid import UUID
import requests
from fastavro import parse_schema, schemaless_writer, schemaless_reader, validate
from confluent_kafka import Producer


URL = "http://schema-registry:8081"


class Codec:
    def __init__(self):
        self.schemas = {
            v: json.loads(Path(f"schemas/warehouse-event-v{v}.avsc").read_text())
            for v in (1, 2)
        }
        self.ids = {}
        self.by_id = {}
        for v in (1, 2):
            r = requests.get(
                f"{URL}/subjects/warehouse-events-value/versions/{v}", timeout=10
            )
            r.raise_for_status()
            value = r.json()
            self.ids[v] = value["id"]
            self.by_id[value["id"]] = (v, parse_schema(json.loads(value["schema"])))
        self.reader = parse_schema(self.schemas[2])

    def encode(self, event, version):
        schema = parse_schema(self.schemas[version])
        value = dict(event)
        value["event_id"] = str(UUID(value["event_id"]))
        if isinstance(value["timestamp"], str):
            ts = datetime.fromisoformat(value["timestamp"].replace("Z", "+00:00"))
            if ts.tzinfo is None:
                raise ValueError("UTC timestamp required")
            value["timestamp"] = int(ts.timestamp() * 1000)
        if version == 1:
            value.pop("supplier_id", None)
        validate(value, schema)
        out = io.BytesIO()
        out.write(struct.pack(">bI", 0, self.ids[version]))
        schemaless_writer(out, schema, value)
        return out.getvalue()

    def decode(self, payload):
        if len(payload) < 5 or payload[0] != 0:
            raise ValueError("Invalid Confluent framing")
        schema_id = struct.unpack(">I", payload[1:5])[0]
        if schema_id not in self.by_id:
            raise ValueError(f"Unsupported schema ID {schema_id}")
        version, writer = self.by_id[schema_id]
        record = schemaless_reader(io.BytesIO(payload[5:]), writer, self.reader)
        record["event_id"] = str(record["event_id"])
        record["timestamp"] = record["timestamp"].astimezone(timezone.utc).isoformat()
        if version == 1:
            record["supplier_id"] = None
        elif version == 2:
            record["supplier_id"] = record.get("supplier_id")
        return record, version


def producer():
    return Producer(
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


def deliver(client, topic, key, payload, headers=None):
    import time

    result = []
    client.produce(
        topic,
        key=key,
        value=payload,
        headers=headers or [],
        on_delivery=lambda err, msg: result.append((err, msg)),
    )
    end = time.monotonic() + 12
    while not result and time.monotonic() < end:
        client.poll(0.1)
    if not result or result[0][0] is not None:
        raise RuntimeError("Kafka publication failed or unknown")
    return result[0][1]
