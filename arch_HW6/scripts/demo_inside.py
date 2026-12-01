import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import requests
from app.db import Store
from scripts.probe import read_dlq

BASE = datetime(2022, 1, 1, 12, tzinfo=timezone.utc)


def publish(kind, product, second=0, version=2, identity=None, **extra):
    value = {
        "event_id": identity or str(uuid4()),
        "event_type": kind,
        "product_id": product,
        "zone_id": "ZONE-A",
        "timestamp": (BASE + timedelta(seconds=second)).isoformat(),
        **extra,
    }
    r = requests.post(
        "http://wms:8080/events",
        params={"schema_version": version},
        json=value,
        timeout=20,
    )
    r.raise_for_status()
    return value


def done(value):
    import time

    for _ in range(120):
        r = requests.get("http://consumer:8080/events/" + value["event_id"], timeout=10)
        if r.status_code == 200:
            print("EVENT", value["event_type"], r.json()["outcome"], flush=True)
            return r.json()
        time.sleep(0.25)
    raise AssertionError("Event not processed")


def show(store, product):
    queries = [
        ("SELECT * FROM inventory_by_product_zone WHERE product_id=%s", (product,)),
        ("SELECT * FROM inventory_by_product WHERE product_id=%s", (product,)),
        (
            "SELECT * FROM inventory_by_zone WHERE zone_id=%s AND product_id=%s",
            ("ZONE-A", product),
        ),
    ]
    for query, params in queries:
        print("CQL>", query, "PARAMS", params, flush=True)
        print(
            json.dumps(
                list(store.execute(query, params)), default=str, ensure_ascii=False
            ),
            flush=True,
        )


def main():
    key = uuid4().hex[:8]
    p = "DEMO-CHECK-" + key
    order = "DEMO-ORDER-" + key
    store = Store()
    try:
        first = publish("PRODUCT_RECEIVED", p, quantity=100)
        done(first)
        show(store, p)
        publish("PRODUCT_RECEIVED", p, identity=first["event_id"], quantity=100)
        done(publish("PRODUCT_RESERVED", p, 1, quantity=30))
        row = store.inventory(p, "ZONE-A")
        assert (row["available_quantity"], row["reserved_quantity"]) == (70, 30)
        done(
            publish(
                "PRODUCT_MOVED",
                p,
                2,
                from_zone_id="ZONE-A",
                to_zone_id="ZONE-B",
                quantity=20,
            )
        )
        assert store.inventory(p, "ZONE-B")["available_quantity"] == 20
        done(publish("PRODUCT_SHIPPED", p, 3, quantity=10))
        assert store.inventory(p, "ZONE-A")["available_quantity"] == 40
        done(
            publish(
                "ORDER_CREATED",
                p,
                4,
                order_id=order,
                items=[{"product_id": p, "zone_id": "ZONE-A", "quantity": 15}],
            )
        )
        assert store.inventory(p, "ZONE-A")["reserved_quantity"] == 45
        done(publish("ORDER_COMPLETED", p, 5, order_id=order))
        assert store.inventory(p, "ZONE-A")["reserved_quantity"] == 30
        show(store, p)
        print(
            "PASS: cycle, duplicate event and three consistent read models", flush=True
        )
        q = "LATE-" + key
        done(publish("PRODUCT_RECEIVED", q, quantity=100))
        done(publish("PRODUCT_SHIPPED", q, 300, quantity=20))
        row = done(publish("PRODUCT_RECEIVED", q, 120, quantity=50))
        assert row["outcome"] == "STALE"
        assert store.inventory(q, "ZONE-A")["available_quantity"] == 80
        show(store, q)
        for v, supplier in [(1, None), (2, "SUP-001")]:
            value = publish(
                "PRODUCT_RECEIVED",
                f"V{v}-" + key,
                version=v,
                quantity=10,
                **({"supplier_id": supplier} if v == 2 else {}),
            )
            done(value)
            assert (
                store.inventory(value["product_id"], "ZONE-A")["supplier_id"]
                == supplier
            )
            show(store, value["product_id"])
        bad = publish("PRODUCT_SHIPPED", "BAD-" + key, quantity=-5)
        error = read_dlq(bad["event_id"])
        assert error["error_code"] == "VALIDATION_ERROR"
        print("DLQ>", json.dumps(error, ensure_ascii=False), flush=True)
        done(publish("PRODUCT_RECEIVED", "AFTER-DLQ-" + key, quantity=1))
        print(
            "PASS: out-of-order=80, V1 null / V2 SUP-001, DLQ and following valid event.",
            flush=True,
        )
    finally:
        store.close()


if __name__ == "__main__":
    main()
