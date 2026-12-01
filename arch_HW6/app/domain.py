import hashlib
import json
from datetime import datetime
from uuid import UUID


class DomainError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def require(condition, code, message):
    if not condition:
        raise DomainError(code, message)


def fingerprint(event):
    return hashlib.sha256(
        json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def create_plan(store, event, version, partition, offset):
    require(
        event["warehouse_id"] == "main",
        "VALIDATION_ERROR",
        "Only warehouse main is supported",
    )
    kind = event["event_type"]
    moment = int(datetime.fromisoformat(event["timestamp"]).timestamp() * 1000)
    order = None
    items = []
    if kind == "ORDER_CREATED":
        require(bool(event.get("order_id")), "VALIDATION_ERROR", "order_id required")
        require(
            0 < len(event["items"]) <= 20,
            "VALIDATION_ERROR",
            "Order requires 1..20 items",
        )
        order = store.one(
            "SELECT * FROM orders_by_id WHERE order_id=%s", (event["order_id"],)
        )
        require(order is None, "ORDER_EXISTS", "Order already exists")
        combined = {}
        for item in event["items"]:
            require(
                bool(item["product_id"])
                and bool(item["zone_id"])
                and item["quantity"] > 0,
                "VALIDATION_ERROR",
                "Order item fields and positive quantity required",
            )
            key = (item["product_id"], item["zone_id"])
            combined[key] = combined.get(key, 0) + item["quantity"]
        items = [
            {"product_id": p, "zone_id": z, "quantity": q}
            for (p, z), q in sorted(combined.items())
        ]
    elif kind == "ORDER_COMPLETED":
        require(bool(event.get("order_id")), "VALIDATION_ERROR", "order_id required")
        order = store.one(
            "SELECT * FROM orders_by_id WHERE order_id=%s", (event["order_id"],)
        )
        require(order is not None, "ORDER_NOT_FOUND", "Order does not exist")
        if moment <= order["last_event_timestamp"]:
            return finish_plan(
                store, event, version, partition, offset, [], [], moment, "STALE"
            )
        require(
            order["status"] == "CREATED",
            "INVALID_STATE_TRANSITION",
            "Only CREATED order can complete",
        )
        items = json.loads(order["items_json"])
    else:
        require(
            bool(event.get("product_id")), "VALIDATION_ERROR", "product_id required"
        )
        if kind == "PRODUCT_MOVED":
            require(
                bool(event.get("from_zone_id"))
                and bool(event.get("to_zone_id"))
                and event["from_zone_id"] != event["to_zone_id"],
                "VALIDATION_ERROR",
                "Two distinct zones required",
            )
        else:
            require(bool(event.get("zone_id")), "VALIDATION_ERROR", "zone_id required")
        if kind == "INVENTORY_COUNTED":
            q = event.get("counted_quantity")
            require(
                q is not None and 0 <= q <= 1000000000,
                "VALIDATION_ERROR",
                "counted_quantity must be nonnegative",
            )
        else:
            q = event.get("quantity")
            require(
                q is not None and 0 < q <= 1000000000,
                "VALIDATION_ERROR",
                "quantity must be positive",
            )
        items = [
            {
                "product_id": event["product_id"],
                "zone_id": event["from_zone_id"]
                if kind == "PRODUCT_MOVED"
                else event["zone_id"],
                "quantity": q,
            }
        ]
    products = sorted({item["product_id"] for item in items})
    totals = {p: store.total(p) for p in products}
    if any(moment <= t["last_event_timestamp"] for t in totals.values()):
        return finish_plan(
            store, event, version, partition, offset, [], products, moment, "STALE"
        )
    original = {}
    changed = {}
    zones = {}
    occupancy = {}

    def inv(p, z):
        if (p, z) not in changed:
            zone = store.one("SELECT * FROM zones WHERE zone_id=%s", (z,))
            require(zone is not None, "ZONE_NOT_FOUND", f"Unknown zone {z}")
            zones[z] = zone
            row = store.inventory(p, z)
            original[(p, z)] = dict(row)
            changed[(p, z)] = dict(row)
        return changed[(p, z)]

    for item in items:
        p, z, q = item["product_id"], item["zone_id"], item["quantity"]
        row = inv(p, z)
        if kind == "PRODUCT_RECEIVED":
            row["available_quantity"] += q
            row["supplier_id"] = event["supplier_id"]
        elif kind == "PRODUCT_SHIPPED":
            require(
                row["available_quantity"] >= q,
                "INSUFFICIENT_STOCK",
                "Not enough available stock",
            )
            row["available_quantity"] -= q
        elif kind == "PRODUCT_MOVED":
            require(
                row["available_quantity"] >= q,
                "INSUFFICIENT_STOCK",
                "Not enough stock to move",
            )
            row["available_quantity"] -= q
            inv(p, event["to_zone_id"])["available_quantity"] += q
        elif kind in ("PRODUCT_RESERVED", "ORDER_CREATED"):
            require(
                row["available_quantity"] >= q,
                "INSUFFICIENT_STOCK",
                "Not enough available stock to reserve",
            )
            row["available_quantity"] -= q
            row["reserved_quantity"] += q
            if kind == "PRODUCT_RESERVED":
                row["manual_reserved_quantity"] += q
        elif kind == "PRODUCT_RELEASED":
            require(
                row["manual_reserved_quantity"] >= q,
                "INSUFFICIENT_RESERVE",
                "Cannot release stock reserved by orders",
            )
            row["reserved_quantity"] -= q
            row["manual_reserved_quantity"] -= q
            row["available_quantity"] += q
        elif kind == "ORDER_COMPLETED":
            require(
                row["reserved_quantity"] - row["manual_reserved_quantity"] >= q,
                "INSUFFICIENT_RESERVE",
                "Not enough order-reserved stock",
            )
            row["reserved_quantity"] -= q
        elif kind == "INVENTORY_COUNTED":
            row["available_quantity"] = q
        else:
            raise DomainError("VALIDATION_ERROR", "Unknown event type")
    rows = []
    for (p, z), row in sorted(changed.items()):
        old = original[(p, z)]
        row["last_event_timestamp"] = moment
        require(
            row["available_quantity"] >= 0 and row["reserved_quantity"] >= 0,
            "INVALID_INVENTORY",
            "Negative inventory",
        )
        da = row["available_quantity"] - old["available_quantity"]
        dr = row["reserved_quantity"] - old["reserved_quantity"]
        totals[p]["total_available"] += da
        totals[p]["total_reserved"] += dr
        totals[p]["last_event_timestamp"] = moment
        if kind == "PRODUCT_RECEIVED":
            totals[p]["supplier_id"] = event["supplier_id"]
        occupancy[z] = occupancy.get(z, 0) + da + dr
        rows.extend(
            [
                {"table": "inventory_by_product_zone", "data": row},
                {"table": "inventory_by_zone", "data": dict(row)},
            ]
        )
    for z, delta in sorted(occupancy.items()):
        current = store.one(
            "SELECT occupied_quantity FROM zone_state WHERE zone_id=%s", (z,)
        )
        occupied = (current["occupied_quantity"] if current else 0) + delta
        require(
            0 <= occupied <= zones[z]["capacity"],
            "ZONE_CAPACITY_EXCEEDED",
            f"Zone {z} capacity exceeded",
        )
        rows.append(
            {
                "table": "zone_state",
                "data": {"zone_id": z, "occupied_quantity": occupied},
            }
        )
    rows.extend({"table": "inventory_by_product", "data": t} for t in totals.values())
    rows.extend(
        {"table": "products_by_id", "data": {"product_id": p, "sku": p}}
        for p in products
    )
    if kind.startswith("ORDER_"):
        rows.append(
            {
                "table": "orders_by_id",
                "data": {
                    "order_id": event["order_id"],
                    "status": "CREATED" if kind == "ORDER_CREATED" else "COMPLETED",
                    "items_json": json.dumps(items, sort_keys=True),
                    "last_event_timestamp": moment,
                },
            }
        )
    return finish_plan(
        store, event, version, partition, offset, rows, products, moment, "APPLIED"
    )


def finish_plan(
    store, event, version, partition, offset, rows, products, moment, outcome
):
    identity = fingerprint(event)
    rows.append(
        {
            "table": "processed_events",
            "data": {
                "event_id": event["event_id"],
                "fingerprint": identity,
                "outcome": outcome,
                "event_type": event["event_type"],
                "event_timestamp": moment,
                "schema_version": version,
                "kafka_partition": partition,
                "kafka_offset": offset,
                "original_event": json.dumps(event, sort_keys=True),
            },
        }
    )
    day = datetime.fromisoformat(event["timestamp"]).date().isoformat()
    for p in sorted(set(products)):
        rows.append(
            {
                "table": "event_history_by_product",
                "data": {
                    "product_id": p,
                    "event_day": day,
                    "event_timestamp": moment,
                    "event_id": event["event_id"],
                    "event_type": event["event_type"],
                    "outcome": outcome,
                    "schema_version": version,
                    "supplier_id": event["supplier_id"],
                },
            }
        )
    epoch = store.one(
        "SELECT epoch_us FROM stream_clock WHERE name='warehouse-events'"
    )["epoch_us"]
    return {
        "event_id": event["event_id"],
        "fingerprint": identity,
        "outcome": outcome,
        "write_timestamp_us": epoch + offset,
        "rows": rows,
    }


def handle(store, event, version, partition, offset, after_write=None):
    identity = fingerprint(event)
    old = store.one(
        "SELECT fingerprint FROM processed_events WHERE event_id=%s",
        (UUID(event["event_id"]),),
    )
    if old:
        require(
            old["fingerprint"] == identity,
            "EVENT_ID_CONFLICT",
            "event_id reused with different payload",
        )
        saved = store.get_plan(event["event_id"])
        if saved and not saved["confirmed"]:
            store.write(saved)
            store.confirm(event["event_id"])
        return "DUPLICATE"
    plan = store.get_plan(event["event_id"])
    if plan:
        require(
            plan["fingerprint"] == identity,
            "EVENT_ID_CONFLICT",
            "event_id reused with different payload",
        )
    else:
        plan = store.save_plan(create_plan(store, event, version, partition, offset))
        require(
            plan["fingerprint"] == identity,
            "EVENT_ID_CONFLICT",
            "event_id reused with different payload",
        )
    store.write(plan)
    if after_write:
        after_write()
    store.confirm(event["event_id"])
    return plan["outcome"]
