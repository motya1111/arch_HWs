import json
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import pytest
import requests
from confluent_kafka import Consumer
from app.db import Store
from app.domain import handle

WMS = "http://wms:8080"
STATE = "http://consumer:8080"
BASE = datetime(2020, 1, 1, 12, tzinfo=timezone.utc)


def wait_for(fn, timeout=60):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        value = fn()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError("Condition not reached")


def event(kind="PRODUCT_RECEIVED", product=None, seconds=0, **extra):
    return {
        "event_id": str(uuid4()),
        "warehouse_id": "main",
        "event_type": kind,
        "timestamp": (BASE + timedelta(seconds=seconds)).isoformat(),
        "product_id": product or "SKU-" + uuid4().hex[:12],
        "zone_id": "ZONE-A",
        "quantity": 1,
        **extra,
    }


def send(value, version=2):
    r = requests.post(
        WMS + "/events", params={"schema_version": version}, json=value, timeout=20
    )
    assert r.status_code == 201, r.text
    return r.json()


def processed(identity, outcome="APPLIED"):
    def lookup():
        r = requests.get(STATE + "/events/" + identity, timeout=10)
        return r.json() if r.status_code == 200 else None

    row = wait_for(lookup)
    assert row["outcome"] == outcome, row
    return row


def inventory(product, zone="ZONE-A"):
    r = requests.get(f"{STATE}/inventory/products/{product}/zones/{zone}", timeout=10)
    r.raise_for_status()
    return r.json()


def apply(value, version=2, outcome="APPLIED"):
    send(value, version)
    return processed(value["event_id"], outcome)


def barrier():
    apply(event())


def dlq(identity):
    client = Consumer(
        {
            "bootstrap.servers": "kafka:9092",
            "group.id": "test-dlq-" + uuid4().hex,
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
        }
    )
    client.subscribe(["warehouse-events-dlq"])
    try:
        end = time.monotonic() + 45
        while time.monotonic() < end:
            msg = client.poll(0.5)
            if msg and not msg.error():
                value = json.loads(msg.value())
                if (value.get("original_event") or {}).get("event_id") == identity:
                    return value
        raise AssertionError("Expected DLQ record not found")
    finally:
        client.close()


def test_schema_versions_and_topology():
    url = "http://schema-registry:8081"
    assert requests.get(
        url + "/subjects/warehouse-events-value/versions", timeout=10
    ).json() == [1, 2]
    for v in (1, 2):
        schema = requests.get(
            url + f"/subjects/warehouse-events-value/versions/{v}", timeout=10
        ).json()
        fields = json.loads(schema["schema"])["fields"]
        assert ("supplier_id" in [f["name"] for f in fields]) == (v == 2)
    store = Store()
    try:
        keyspace = store.one(
            "SELECT replication FROM system_schema.keyspaces WHERE keyspace_name='warehouse'"
        )["replication"]
        assert keyspace["dc1"] == "3" and keyspace["class"].endswith(
            "NetworkTopologyStrategy"
        )
        assert len(store.cluster.metadata.all_hosts()) == 3
        assert list(store.execute("SELECT version FROM schema_migrations")) == [
            {"version": 1},
            {"version": 2},
        ] or {
            r["version"] for r in store.execute("SELECT version FROM schema_migrations")
        } == {1, 2}
    finally:
        store.close()


def test_complete_warehouse_cycle_and_all_denormalized_views():
    product = "CYCLE-" + uuid4().hex[:10]
    order = "ORDER-" + uuid4().hex[:10]
    apply(event(product=product, quantity=100, supplier_id="SUP-001"))
    assert inventory(product)["available_quantity"] == 100
    store = Store()
    try:
        assert store.total(product)["total_available"] == 100
        assert (
            store.one(
                "SELECT * FROM inventory_by_zone WHERE zone_id=%s AND product_id=%s",
                ("ZONE-A", product),
            )["available_quantity"]
            == 100
        )
    finally:
        store.close()
    apply(event("PRODUCT_RESERVED", product, 1, quantity=30))
    row = inventory(product)
    assert (row["available_quantity"], row["reserved_quantity"]) == (70, 30)
    apply(
        event(
            "PRODUCT_MOVED",
            product,
            2,
            zone_id=None,
            from_zone_id="ZONE-A",
            to_zone_id="ZONE-B",
            quantity=20,
        )
    )
    assert inventory(product)["available_quantity"] == 50
    assert inventory(product, "ZONE-B")["available_quantity"] == 20
    apply(event("PRODUCT_SHIPPED", product, 3, quantity=10))
    assert inventory(product)["available_quantity"] == 40
    apply(
        event(
            "ORDER_CREATED",
            product,
            4,
            order_id=order,
            items=[{"product_id": product, "zone_id": "ZONE-A", "quantity": 15}],
        )
    )
    row = inventory(product)
    assert (row["available_quantity"], row["reserved_quantity"]) == (25, 45)
    apply(event("ORDER_COMPLETED", product, 5, order_id=order))
    row = inventory(product)
    assert (row["available_quantity"], row["reserved_quantity"]) == (25, 30)
    assert (
        requests.get(STATE + "/orders/" + order, timeout=10).json()["status"]
        == "COMPLETED"
    )
    apply(event("PRODUCT_RELEASED", product, 6, quantity=30))
    assert inventory(product)["reserved_quantity"] == 0
    apply(event("INVENTORY_COUNTED", product, 7, counted_quantity=40))
    row = inventory(product)
    assert row["available_quantity"] == 40
    store = Store()
    try:
        total = store.total(product)
        assert (total["total_available"], total["total_reserved"]) == (60, 0)
        per_zone = list(
            store.execute(
                "SELECT * FROM inventory_by_product_zone WHERE product_id=%s",
                (product,),
            )
        )
        assert len(per_zone) == 2
        for source in per_zone:
            mirror = store.one(
                "SELECT * FROM inventory_by_zone WHERE zone_id=%s AND product_id=%s",
                (source["zone_id"], product),
            )
            assert mirror == source
        history = list(
            store.execute(
                "SELECT * FROM event_history_by_product WHERE product_id=%s AND event_day=%s",
                (product, "2020-01-01"),
            )
        )
        assert len(history) == 8
        print("CQL inventory by zones:", per_zone)
        print("CQL inventory total:", total)
    finally:
        store.close()


def test_move_uses_explicit_source_even_with_generic_zone_field():
    product = "MOVE-" + uuid4().hex[:10]
    apply(event(product=product, zone_id="ZONE-B", quantity=20))
    apply(
        event(
            "PRODUCT_MOVED",
            product=product,
            seconds=1,
            from_zone_id="ZONE-B",
            to_zone_id="ZONE-A",
            zone_id="ZONE-A",
            quantity=5,
        )
    )
    assert inventory(product, "ZONE-B")["available_quantity"] == 15
    assert inventory(product, "ZONE-A")["available_quantity"] == 5


def test_duplicate_and_conflicting_event_id():
    value = event(quantity=50)
    apply(value)
    send(value)
    barrier()
    assert inventory(value["product_id"])["available_quantity"] == 50
    send({**value, "quantity": 999})
    error = dlq(value["event_id"])
    assert error["error_code"] == "EVENT_ID_CONFLICT"
    barrier()
    assert inventory(value["product_id"])["available_quantity"] == 50
    assert (
        'events_ignored_total{reason="DUPLICATE"}'
        in requests.get(STATE + "/metrics", timeout=10).text
    )


def test_out_of_order_and_equal_timestamp():
    product = "ORDERING-" + uuid4().hex[:10]
    apply(event(product=product, quantity=100))
    apply(event("PRODUCT_SHIPPED", product, 300, quantity=20))
    stale = event(product=product, seconds=120, quantity=50)
    apply(stale, outcome="STALE")
    equal = event(product=product, seconds=300, quantity=50)
    apply(equal, outcome="STALE")
    assert inventory(product)["available_quantity"] == 80
    print("Out-of-order state:", inventory(product))


def test_dlq_does_not_block_and_preserves_input():
    value = event("PRODUCT_SHIPPED", quantity=-5)
    publication = send(value)
    error = dlq(value["event_id"])
    assert error["original_event"]["quantity"] == -5
    assert error["original_event"]["event_type"] == "PRODUCT_SHIPPED"
    assert (
        error["error_code"] == "VALIDATION_ERROR"
        and "positive" in error["error_reason"]
    )
    assert (
        error["kafka_metadata"]["partition"] == publication["partition"]
        and error["kafka_metadata"]["offset"] == publication["offset"]
    )
    assert error["original_bytes_base64"] and error["failed_at"]
    barrier()
    assert requests.get(STATE + "/health", timeout=10).status_code == 200


@pytest.mark.parametrize(
    "kind,extra,code",
    [
        ("PRODUCT_SHIPPED", {"quantity": 5}, "INSUFFICIENT_STOCK"),
        ("PRODUCT_RELEASED", {"quantity": 1}, "INSUFFICIENT_RESERVE"),
        (
            "PRODUCT_MOVED",
            {"from_zone_id": "ZONE-A", "to_zone_id": "ZONE-A", "quantity": 1},
            "VALIDATION_ERROR",
        ),
        ("INVENTORY_COUNTED", {"counted_quantity": -1}, "VALIDATION_ERROR"),
        ("PRODUCT_RECEIVED", {"zone_id": "MISSING", "quantity": 1}, "ZONE_NOT_FOUND"),
        ("ORDER_COMPLETED", {"order_id": "missing-order"}, "ORDER_NOT_FOUND"),
    ],
)
def test_business_errors(kind, extra, code):
    value = event(kind, **extra)
    send(value)
    assert dlq(value["event_id"])["error_code"] == code
    assert inventory(value["product_id"])["available_quantity"] == 0


def test_order_creation_has_no_partial_effects():
    a = event(quantity=10)
    b = event(quantity=2)
    apply(a)
    apply(b)
    order = event(
        "ORDER_CREATED",
        seconds=10,
        order_id="BAD-" + uuid4().hex[:10],
        items=[
            {"product_id": a["product_id"], "zone_id": "ZONE-A", "quantity": 5},
            {"product_id": b["product_id"], "zone_id": "ZONE-A", "quantity": 3},
        ],
    )
    send(order)
    assert dlq(order["event_id"])["error_code"] == "INSUFFICIENT_STOCK"
    assert inventory(a["product_id"])["available_quantity"] == 10
    assert inventory(a["product_id"])["reserved_quantity"] == 0
    assert (
        requests.get(STATE + "/orders/" + order["order_id"], timeout=10).status_code
        == 404
    )


def test_manual_release_cannot_steal_order_reserve():
    a = event(quantity=10)
    apply(a)
    order = "PROTECTED-" + uuid4().hex[:10]
    apply(
        event(
            "ORDER_CREATED",
            a["product_id"],
            1,
            order_id=order,
            items=[{"product_id": a["product_id"], "zone_id": "ZONE-A", "quantity": 5}],
        )
    )
    release = event("PRODUCT_RELEASED", a["product_id"], 2, quantity=5)
    send(release)
    assert dlq(release["event_id"])["error_code"] == "INSUFFICIENT_RESERVE"
    assert inventory(a["product_id"])["reserved_quantity"] == 5


def test_zone_capacity():
    first = event(zone_id="ZONE-SMALL", quantity=10)
    apply(first)
    extra = event(zone_id="ZONE-SMALL")
    send(extra)
    assert dlq(extra["event_id"])["error_code"] == "ZONE_CAPACITY_EXCEEDED"
    assert inventory(extra["product_id"], "ZONE-SMALL")["available_quantity"] == 0


def test_v1_v2_are_consumed_together():
    a = event(quantity=7)
    b = event(quantity=9, supplier_id="SUP-001")
    row1 = apply(a, version=1)
    row2 = apply(b, version=2)
    assert row1["schema_version"] == 1 and row2["schema_version"] == 2
    store = Store()
    try:
        for value, supplier in [(a, None), (b, "SUP-001")]:
            p = value["product_id"]
            assert store.inventory(p, "ZONE-A")["supplier_id"] == supplier
            assert store.total(p)["supplier_id"] == supplier
            assert (
                store.one(
                    "SELECT supplier_id FROM inventory_by_zone WHERE zone_id=%s AND product_id=%s",
                    ("ZONE-A", p),
                )["supplier_id"]
                == supplier
            )
    finally:
        store.close()


def test_saved_plan_recovery_after_write_before_confirmation():
    store = Store()
    zone = "RECOVERY-" + uuid4().hex[:8]
    store.execute("INSERT INTO zones(zone_id,capacity) VALUES(%s,%s)", (zone, 100))
    value = event(quantity=23, zone_id=zone)
    value.update(
        {
            "from_zone_id": None,
            "to_zone_id": None,
            "order_id": None,
            "counted_quantity": None,
            "items": [],
            "supplier_id": None,
        }
    )

    def crash():
        raise RuntimeError("simulated process death after batch")

    try:
        with pytest.raises(RuntimeError):
            handle(store, value, 2, 0, 999999, crash)
        assert store.inventory(value["product_id"], zone)["available_quantity"] == 23
        assert not store.get_plan(value["event_id"])["confirmed"]
        assert handle(store, value, 2, 0, 999999) == "DUPLICATE"
        assert store.inventory(value["product_id"], zone)["available_quantity"] == 23
        assert store.get_plan(value["event_id"])["confirmed"]
    finally:
        store.close()


def test_metrics_prometheus_and_dashboard():
    text = requests.get(STATE + "/metrics", timeout=10).text
    for name in [
        "consumer_lag",
        "events_processed_total",
        "event_processing_duration_seconds_bucket",
        "cassandra_write_errors_total",
    ]:
        assert name in text, name
    wait_for(
        lambda: requests.get(
            "http://prometheus:9090/api/v1/query",
            params={"query": 'sum(consumer_lag{job="warehouse-lag"})'},
            timeout=10,
        ).json()["data"]["result"]
    )
    dashboard = requests.get(
        "http://grafana:3000/api/dashboards/uid/warehouse-state",
        auth=("admin", "warehouse_local"),
        timeout=10,
    )
    assert dashboard.status_code == 200, dashboard.text
    panels = dashboard.json()["dashboard"]["panels"]
    assert len(panels) >= 3
    for panel in panels:
        expr = panel["targets"][0]["expr"]
        result = requests.get(
            "http://prometheus:9090/api/v1/query", params={"query": expr}, timeout=10
        )
        assert result.status_code == 200 and result.json()["status"] == "success", (
            result.text
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": "bad"},
        {"timestamp": "2020-01-01T12:00:00"},
        {"event_type": "UNKNOWN"},
        {"warehouse_id": "other"},
        {"quantity": True},
    ],
)
def test_structurally_invalid_requests(changes):
    r = requests.post(WMS + "/events", json=event(**changes), timeout=10)
    assert r.status_code == 422, r.text


def test_failed_write_is_counted():
    from prometheus_client import CollectorRegistry, Counter, generate_latest

    class UnavailableSession:
        def execute(self, *args, **kwargs):
            raise RuntimeError("write unavailable")

    registry = CollectorRegistry()
    metric = Counter("cassandra_write_errors_total", "Failed writes", registry=registry)
    store = Store.__new__(Store)
    store.session = UnavailableSession()
    store.on_write_error = metric.inc
    with pytest.raises(RuntimeError):
        store.execute(
            "INSERT INTO health_probe(id,value) VALUES(%s,%s)", ("test", "value")
        )
    assert b"cassandra_write_errors_total 1.0" in generate_latest(registry)
