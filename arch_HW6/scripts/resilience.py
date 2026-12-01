import json
import os
import subprocess
import time
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from uuid import uuid4

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WMS = "http://localhost:" + os.getenv("WMS_PORT", "8087")
STATE = "http://localhost:" + os.getenv("CONSUMER_PORT", "8088")
PROM = "http://localhost:" + os.getenv("PROMETHEUS_PORT", "9096")


def compose(*args):
    r = subprocess.run(
        ["docker", "compose", *args], cwd=ROOT, text=True, capture_output=True
    )
    if r.returncode:
        raise RuntimeError(r.stdout + "\n" + r.stderr)
    return r.stdout.strip()


def api(method, url, value=None, headers=None):
    req = Request(
        url,
        data=json.dumps(value).encode() if value is not None else None,
        headers={"Content-Type": "application/json", **(headers or {})},
        method=method,
    )
    try:
        with urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())
    except URLError:
        return 0, {}


def wait_for(fn, timeout=180):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:
            pass
        time.sleep(1)
    assert fn(), "Timed out waiting for recovery"


def event(product, kind="PRODUCT_RECEIVED", quantity=200, second=0):
    return {
        "event_id": str(uuid4()),
        "event_type": kind,
        "product_id": product,
        "zone_id": "ZONE-A",
        "quantity": quantity,
        "timestamp": (
            datetime(2021, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=second)
        ).isoformat(),
    }


def publish(value, headers=None):
    status, result = api("POST", WMS + "/events", value, headers)
    assert status == 201, (status, result)
    return result


def applied(value):
    return api("GET", STATE + "/events/" + value["event_id"])[0] == 200


def stock(product):
    status, result = api(
        "GET", STATE + "/inventory/products/" + product + "/zones/ZONE-A"
    )
    return result.get("available_quantity") if status == 200 else None


def query(expression):
    from urllib.parse import urlencode

    status, value = api(
        "GET", PROM + "/api/v1/query?" + urlencode({"query": expression})
    )
    if status != 200:
        return None
    rows = value["data"]["result"]
    return float(rows[0]["value"][1]) if rows else None


def probe(action, data):
    return json.loads(
        compose(
            "exec",
            "-T",
            "wms",
            "python",
            "-m",
            "scripts.probe",
            action,
            json.dumps(data),
        )
    )


def nodetool():
    return compose("exec", "-T", "cassandra-1", "nodetool", "status")


def main():
    if os.getenv("COMPOSE_PROJECT_NAME") != "arch-hw6-test":
        raise SystemExit(
            "Fault tests must use isolated arch-hw6-test via scripts/test.sh"
        )
    print("1. Three-node cluster and one-node failure", flush=True)
    wait_for(
        lambda: nodetool().count("UN  ") == 3
        or sum(line.startswith("UN ") for line in nodetool().splitlines()) == 3
    )
    print(nodetool(), flush=True)
    p = "FAILOVER-" + uuid4().hex[:8]
    received = event(p)
    publish(received)
    wait_for(lambda: applied(received))
    compose("stop", "cassandra-2")
    try:
        shipped = event(p, "PRODUCT_SHIPPED", 50, 1)
        publish(shipped)
        wait_for(lambda: applied(shipped))
        assert stock(p) == 150
        assert api("GET", STATE + "/health")[0] == 200
        for level in ["ONE", "QUORUM", "ALL"]:
            result = probe("consistency", {"product_id": p, "level": level})
            print(level, result, flush=True)
            assert result["ok"] == (level != "ALL")
            if result["ok"]:
                assert result["row"]["total_available"] == 150
        print("PASS: QUORUM processing continues with one node down", flush=True)
        print("2. Lost quorum: readiness 503 and uncommitted pending event", flush=True)
        compose("stop", "cassandra-3")
        try:
            wait_for(lambda: api("GET", STATE + "/health")[0] == 503, 60)
            pending = event(p, "PRODUCT_RECEIVED", 10, 2)
            publish(pending)
            wait_for(
                lambda: (query('sum(consumer_lag{job="warehouse-lag"})') or 0) >= 1, 60
            )
            print(
                "PASS: no quorum -> readiness 503, event offset remains uncommitted",
                flush=True,
            )
        finally:
            compose("start", "cassandra-3")
        wait_for(lambda: api("GET", STATE + "/health")[0] == 200)
        wait_for(lambda: applied(pending))
        assert stock(p) == 160
        print("PASS: readiness recovered, pending event applied once", flush=True)
    finally:
        compose("start", "cassandra-2")
    wait_for(
        lambda: sum(line.startswith("UN ") for line in nodetool().splitlines()) == 3,
        240,
    )
    wait_for(
        lambda: probe("consistency", {"product_id": p, "level": "ALL"}).get("ok"), 120
    )
    print("PASS: three UN nodes restored", flush=True)
    print("3. Real process crash after logged batch, before offset commit", flush=True)
    container = compose("ps", "-q", "consumer")
    before = int(
        subprocess.check_output(
            ["docker", "inspect", "--format", "{{.RestartCount}}", container], text=True
        ).strip()
    )
    crash = event("CRASH-" + uuid4().hex[:8], quantity=37)
    publish(crash, {"X-Test-Fault": "crash_after_batch"})
    wait_for(
        lambda: int(
            subprocess.check_output(
                ["docker", "inspect", "--format", "{{.RestartCount}}", container],
                text=True,
            ).strip()
        )
        > before,
        90,
    )
    wait_for(lambda: api("GET", STATE + "/health")[0] == 200)
    wait_for(lambda: probe("plan", {"event_id": crash["event_id"]}).get("confirmed"))
    assert stock(crash["product_id"]) == 37
    assert probe("plan", {"event_id": crash["event_id"]})["fault_fired"]
    print("PASS: consumer restarted and replay did not double stock", flush=True)
    print("4. Consumer stop: independent lag and firing alert", flush=True)
    wait_for(lambda: query('sum(consumer_lag{job="warehouse-lag"})') == 0, 90)
    compose("stop", "consumer")
    waiting = []
    try:
        for i in range(10):
            value = event("LAG-" + uuid4().hex[:8], quantity=1, second=i)
            publish(value)
            waiting.append(value)
        wait_for(
            lambda: (query('sum(consumer_lag{job="warehouse-lag"})') or 0) >= 10, 60
        )
        wait_for(
            lambda: query(
                'ALERTS{alertname="WarehouseConsumerLagHigh",alertstate="firing"}'
            )
            == 1,
            60,
        )
        print(
            "PASS: lag >=10 and WarehouseConsumerLagHigh FIRING while consumer is stopped",
            flush=True,
        )
    finally:
        compose("start", "consumer")
    wait_for(lambda: api("GET", STATE + "/health")[0] == 200)
    wait_for(lambda: all(applied(v) for v in waiting))
    wait_for(lambda: query('sum(consumer_lag{job="warehouse-lag"})') == 0, 90)
    assert all(stock(v["product_id"]) == 1 for v in waiting)
    print("PASS: committed offsets resumed; lag returned to zero", flush=True)
    print("5. Kafka outage: readiness reports 503", flush=True)
    compose("stop", "kafka")
    try:
        wait_for(lambda: api("GET", STATE + "/health")[0] == 503, 60)
    finally:
        compose("start", "kafka")
    wait_for(lambda: api("GET", STATE + "/health")[0] == 200, 120)
    print(
        "PASS: Kafka connection recovery; all live fault scenarios passed.", flush=True
    )


if __name__ == "__main__":
    main()
