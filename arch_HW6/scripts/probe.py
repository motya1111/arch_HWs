import json
import sys
from uuid import UUID
from cassandra import ConsistencyLevel
from cassandra.query import SimpleStatement
from app.db import Store


def read_dlq(identity):
    import time
    from confluent_kafka import Consumer
    from uuid import uuid4

    client = Consumer(
        {
            "bootstrap.servers": "kafka:9092",
            "group.id": "demo-dlq-" + uuid4().hex,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    client.subscribe(["warehouse-events-dlq"])
    try:
        end = time.monotonic() + 40
        while time.monotonic() < end:
            msg = client.poll(0.5)
            if msg and not msg.error():
                value = json.loads(msg.value())
                if (value.get("original_event") or {}).get("event_id") == identity:
                    return value
        raise AssertionError("DLQ record not found")
    finally:
        client.close()


def main():
    action = sys.argv[1]
    data = json.loads(sys.argv[2]) if len(sys.argv) > 2 else {}
    store = Store()
    try:
        if action == "consistency":
            query = SimpleStatement(
                "SELECT * FROM inventory_by_product WHERE product_id=%s",
                consistency_level=getattr(ConsistencyLevel, data["level"]),
            )
            try:
                result = {
                    "ok": True,
                    "row": store.session.execute(
                        query, (data["product_id"],), timeout=3
                    ).one(),
                }
            except Exception as exc:
                result = {"ok": False, "error": type(exc).__name__}
        elif action == "plan":
            result = store.one(
                "SELECT * FROM event_plans WHERE event_id=%s", (UUID(data["event_id"]),)
            )
        elif action == "state":
            p = data["product_id"]
            z = data.get("zone_id", "ZONE-A")
            result = {
                "inventory_by_product_zone": store.inventory(p, z),
                "inventory_by_product": store.total(p),
                "inventory_by_zone": store.one(
                    "SELECT * FROM inventory_by_zone WHERE zone_id=%s AND product_id=%s",
                    (z, p),
                ),
            }
        elif action == "dlq":
            result = read_dlq(data["event_id"])
        else:
            raise ValueError("Unknown probe action")
        print(json.dumps(result, default=str))
    finally:
        store.close()


if __name__ == "__main__":
    main()
