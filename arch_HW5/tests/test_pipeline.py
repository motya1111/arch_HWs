import json
import time
from datetime import datetime, timedelta, timezone, date
from uuid import uuid4
import pytest
import requests
from confluent_kafka.admin import AdminClient
from app.common import ch, pg, s3
from app.generator import session_events

MOVIE = "http://movie:8080"
AGG = "http://aggregator:8080"


def wait_for(fn, timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = fn()
        if result:
            return result
        time.sleep(0.3)
    raise AssertionError("Condition not reached before timeout")


def event(**overrides):
    return {
        "event_id": str(uuid4()),
        "user_id": "test-" + uuid4().hex,
        "movie_id": "film-test",
        "event_type": "VIEW_STARTED",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "device_type": "MOBILE",
        "session_id": str(uuid4()),
        "progress_seconds": 0,
        **overrides,
    }


def send(value):
    response = requests.post(MOVIE + "/events", json=value, timeout=20)
    assert response.status_code == 201, response.text
    assert response.json()["event_id"] == value["event_id"]


def test_schema_and_partitions():
    schema = requests.get(
        "http://schema-registry:8081/subjects/movie-events-value/versions/latest",
        timeout=10,
    ).json()
    assert schema["version"] == 1
    assert len(json.loads(schema["schema"])["fields"]) == 8
    partitions = (
        AdminClient({"bootstrap.servers": "kafka:9092"})
        .list_topics("movie-events", timeout=10)
        .topics["movie-events"]
        .partitions
    )
    assert len(partitions) == 3
    assert all(len(p.replicas) == 1 for p in partitions.values())


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": "bad"},
        {"event_type": "WATCH"},
        {"device_type": "PHONE"},
        {"progress_seconds": -1},
        {"progress_seconds": True},
        {"progress_seconds": None},
        {"progress_seconds": 1},
        {"timestamp": "2026-01-01T00:00:00"},
        {"user_id": ""},
        {"extra": "bad"},
    ],
)
def test_invalid(changes):
    response = requests.post(MOVIE + "/events", json=event(**changes), timeout=10)
    assert response.status_code == 422, response.text


def test_complete_ingestion_and_deduplication():
    value = event(timestamp="2001-02-01T10:00:00.123Z")
    send(value)
    send(value)
    client = ch()
    try:
        rows = wait_for(
            lambda: client.query(
                "SELECT toString(event_id),user_id,movie_id,toString(event_type),toUnixTimestamp64Milli(timestamp),toString(device_type),session_id,progress_seconds FROM events WHERE event_id={id:UUID}",
                parameters={"id": value["event_id"]},
            ).result_rows
        )
        assert rows == [
            (
                value["event_id"],
                value["user_id"],
                value["movie_id"],
                "VIEW_STARTED",
                int(
                    datetime.fromisoformat(
                        value["timestamp"].replace("Z", "+00:00")
                    ).timestamp()
                    * 1000
                ),
                "MOBILE",
                value["session_id"],
                0,
            )
        ]
        time.sleep(1)
        assert (
            client.query(
                "SELECT count() FROM events WHERE event_id={id:UUID}",
                parameters={"id": value["event_id"]},
            ).first_row[0]
            == 1
        )
        searched = event(event_type="SEARCHED", progress_seconds=None)
        send(searched)
        assert wait_for(
            lambda: client.query(
                "SELECT isNull(progress_seconds) FROM events WHERE event_id={id:UUID}",
                parameters={"id": searched["event_id"]},
            ).result_rows
        ) == [(1,)]
    finally:
        client.close()


def test_generator_sequences():
    values = list(session_events("u", "m", datetime.now(timezone.utc)))
    views = [v for v in values if v["event_type"].startswith("VIEW_")]
    assert [v["event_type"] for v in views] == [
        "VIEW_STARTED",
        "VIEW_PAUSED",
        "VIEW_RESUMED",
        "VIEW_FINISHED",
    ]
    assert [v["progress_seconds"] for v in views] == sorted(
        v["progress_seconds"] for v in views
    )
    assert len({v["session_id"] for v in values}) == 1
    assert len({v["event_id"] for v in values}) == len(values)


def test_metrics_cohorts_idempotence_and_export():
    base = date(2001, 1, 1)
    a = "cohort-a-" + uuid4().hex
    b = "cohort-b-" + uuid4().hex
    c = "cohort-c-" + uuid4().hex
    values = []
    for offset, user, finish, duration in [
        (0, a, True, 120),
        (0, b, False, 120),
        (1, a, True, 240),
        (1, c, False, 120),
        (7, a, True, 300),
    ]:
        moment = datetime.combine(
            base + timedelta(days=offset), datetime.min.time(), timezone.utc
        ) + timedelta(hours=12)
        values.extend(
            session_events(
                user, "cohort-film", moment, finish=finish, duration=duration
            )
        )
    for v in values:
        send(v)
    client = ch()
    try:
        wait_for(
            lambda: client.query(
                "SELECT count() FROM events WHERE user_id IN {users:Array(String)}",
                parameters={"users": [a, b, c]},
            ).first_row[0]
            >= len(values)
        )
        for _ in range(2):
            response = requests.post(
                AGG + "/recalculate", params={"date": str(base)}, timeout=60
            )
            assert response.status_code == 200, response.text
        with pg() as conn:
            rows = conn.execute(
                "SELECT metric,dimension,value FROM metrics WHERE date=%s ORDER BY metric,dimension",
                (base,),
            ).fetchall()
        results = {(m, d): v for m, d, v in rows}
        assert results[("dau", "")] == 2
        assert results[("avg_watch_seconds", "")] == 120
        assert results[("view_conversion", "")] == 0.5
        assert results[("top_movie_views", "cohort-film")] == 2
        assert results[("retention_d1", "")] == 50
        assert results[("retention_d7", "")] == 50
        cohorts = client.query(
            "SELECT day,retention FROM latest_cohorts WHERE cohort_date={day:Date} ORDER BY day",
            parameters={"day": base},
        ).result_rows
        assert cohorts == [
            (0, 100.0),
            (1, 50.0),
            (2, 0.0),
            (3, 0.0),
            (4, 0.0),
            (5, 0.0),
            (6, 0.0),
            (7, 50.0),
        ]
        assert len(rows) == 6
        assert (
            client.query(
                "SELECT count() FROM latest_metrics WHERE date={day:Date}",
                parameters={"day": base},
            ).first_row[0]
            == 6
        )
        for _ in range(2):
            response = requests.post(
                AGG + "/export", params={"date": str(base)}, timeout=30
            )
            assert response.status_code == 200, response.text
        key = f"daily/{base}/aggregates.json"
        data = json.loads(
            s3().get_object(Bucket="movie-analytics", Key=key)["Body"].read()
        )
        assert len(data) == 6
        assert {(r["metric"], r["dimension"]): r["value"] for r in data} == results
        assert all(r["date"] == str(base) and r["computed_at"] for r in data)
        assert (
            s3().list_objects_v2(Bucket="movie-analytics", Prefix=f"daily/{base}/")[
                "KeyCount"
            ]
            == 1
        )
        print("E2E metrics:", results)
        print("S3 object:", key, "rows:", len(data))
    finally:
        client.close()


def test_empty_and_immature_metrics():
    value = event()
    send(value)
    client = ch()
    try:
        wait_for(
            lambda: client.query(
                "SELECT count() FROM events WHERE event_id={id:UUID}",
                parameters={"id": value["event_id"]},
            ).first_row[0]
            == 1
        )
    finally:
        client.close()
    day = datetime.now(timezone.utc).date()
    response = requests.post(
        AGG + "/recalculate", params={"date": str(day)}, timeout=60
    )
    assert response.status_code == 200, response.text
    with pg() as conn:
        values = dict(
            conn.execute(
                "SELECT metric,value FROM metrics WHERE date=%s AND dimension=''",
                (day,),
            ).fetchall()
        )
    assert values["retention_d7"] is None
    assert values["dau"] >= 1
    assert values["avg_watch_seconds"] is None
    client = ch()
    try:
        assert (
            client.query(
                "SELECT retention FROM latest_cohorts WHERE cohort_date={day:Date} AND day=7",
                parameters={"day": day},
            ).first_row[0]
            is None
        )
    finally:
        client.close()
    response = requests.post(
        AGG + "/recalculate", params={"date": str(day + timedelta(days=1))}, timeout=10
    )
    assert response.status_code == 400


def test_grafana_provisioning_and_panel_queries():
    auth = ("admin", "cinema_local")
    dashboard = requests.get(
        "http://grafana:3000/api/dashboards/uid/cinema-analytics", auth=auth, timeout=15
    )
    assert dashboard.status_code == 200, dashboard.text
    panels = dashboard.json()["dashboard"]["panels"]
    assert len(panels) >= 3
    for panel in panels:
        for query in panel["targets"]:
            assert "raw_events" not in query["rawSql"]
            response = requests.post(
                "http://grafana:3000/api/ds/query",
                auth=auth,
                json={
                    "from": "946684800000",
                    "to": str(int(time.time() * 1000)),
                    "queries": [
                        {
                            **query,
                            "datasource": {
                                "type": "grafana-clickhouse-datasource",
                                "uid": "clickhouse",
                            },
                            "intervalMs": 1000,
                            "maxDataPoints": 1000,
                        }
                    ],
                },
                timeout=30,
            )
            assert response.status_code == 200, response.text
            result = response.json()["results"]["A"]
            assert not result.get("error"), response.text
            assert result.get("frames"), response.text
            if panel["id"] == 1:
                frame = result["frames"][0]
                assert [f["name"] for f in frame["schema"]["fields"]] == ["Cohort"] + [
                    f"Day {n}" for n in range(8)
                ]
                assert frame["data"]["values"][0], response.text


def test_export_failure_is_retryable(monkeypatch):
    import app.analytics as analytics

    day = date(2001, 3, 1)
    response = requests.post(
        AGG + "/recalculate", params={"date": str(day)}, timeout=60
    )
    assert response.status_code == 200, response.text
    original = analytics.s3
    attempts = []

    def unavailable():
        attempts.append(1)
        raise ConnectionError("S3 unavailable")

    monkeypatch.setattr(analytics, "s3", unavailable)
    with pytest.raises(ConnectionError):
        analytics.run_export(day)
    assert len(attempts) == 3
    with pg() as conn:
        assert (
            conn.execute(
                "SELECT state FROM export_jobs WHERE date=%s", (day,)
            ).fetchone()[0]
            == "PENDING"
        )
    monkeypatch.setattr(analytics, "s3", original)
    analytics.run_export(day)
    with pg() as conn:
        assert (
            conn.execute(
                "SELECT state FROM export_jobs WHERE date=%s", (day,)
            ).fetchone()[0]
            == "DONE"
        )
