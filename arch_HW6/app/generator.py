import os
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import requests
from app.common import log


def operations(product, order):
    start = datetime.now(timezone.utc) - timedelta(minutes=2)
    steps = [
        (
            "PRODUCT_RECEIVED",
            {"zone_id": "ZONE-A", "quantity": 100, "supplier_id": "SUP-DEMO"},
        ),
        ("PRODUCT_RESERVED", {"zone_id": "ZONE-A", "quantity": 30}),
        (
            "PRODUCT_MOVED",
            {"from_zone_id": "ZONE-A", "to_zone_id": "ZONE-B", "quantity": 20},
        ),
        ("PRODUCT_SHIPPED", {"zone_id": "ZONE-A", "quantity": 10}),
        (
            "ORDER_CREATED",
            {
                "order_id": order,
                "items": [{"product_id": product, "zone_id": "ZONE-A", "quantity": 15}],
            },
        ),
        ("ORDER_COMPLETED", {"order_id": order}),
        ("PRODUCT_RELEASED", {"zone_id": "ZONE-A", "quantity": 30}),
        ("INVENTORY_COUNTED", {"zone_id": "ZONE-A", "counted_quantity": 40}),
    ]
    for i, (kind, extra) in enumerate(steps):
        yield {
            "event_id": str(uuid4()),
            "warehouse_id": "main",
            "event_type": kind,
            "timestamp": (start + timedelta(seconds=i)).isoformat(),
            "product_id": product,
            **extra,
        }


def cycle():
    key = uuid4().hex[:8]
    for event in operations("DEMO-" + key, "ORDER-" + key):
        for attempt in range(5):
            try:
                r = requests.post("http://wms:8080/events", json=event, timeout=15)
                r.raise_for_status()
                break
            except requests.RequestException:
                if attempt == 4:
                    raise
                time.sleep(0.5 * 2**attempt)
    log("generator_cycle_complete", product="DEMO-" + key)


if __name__ == "__main__":
    while True:
        cycle()
        time.sleep(max(5, float(os.getenv("GENERATOR_INTERVAL_SECONDS", "30"))))
