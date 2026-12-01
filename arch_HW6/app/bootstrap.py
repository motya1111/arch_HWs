import time
from pathlib import Path
import requests
from confluent_kafka.admin import AdminClient, NewTopic
from app.common import retry, log
from app.db import Store


def initialize():
    admin = AdminClient({"bootstrap.servers": "kafka:9092"})
    for topic in ["warehouse-events", "warehouse-events-dlq"]:
        future = admin.create_topics(
            [
                NewTopic(
                    topic,
                    num_partitions=3 if topic == "warehouse-events" else 1,
                    replication_factor=1,
                )
            ]
        )[topic]
        try:
            future.result(20)
        except Exception as exc:
            if "TOPIC_ALREADY_EXISTS" not in str(exc):
                raise
    registry = "http://schema-registry:8081"
    r = requests.put(
        registry + "/config/warehouse-events-value",
        json={"compatibility": "BACKWARD"},
        timeout=10,
    )
    r.raise_for_status()
    for version in (1, 2):
        schema = Path(f"schemas/warehouse-event-v{version}.avsc").read_text()
        if version == 2:
            check = requests.post(
                registry + "/compatibility/subjects/warehouse-events-value/versions/1",
                json={"schema": schema, "schemaType": "AVRO"},
                timeout=10,
            )
            check.raise_for_status()
            assert check.json()["is_compatible"]
        r = requests.post(
            registry + "/subjects/warehouse-events-value/versions",
            json={"schema": schema, "schemaType": "AVRO"},
            timeout=10,
        )
        r.raise_for_status()
        log("schema_registered", version=version, schema_id=r.json()["id"])
    store = Store(None)
    try:
        store.execute(
            "CREATE KEYSPACE IF NOT EXISTS warehouse WITH replication={'class':'NetworkTopologyStrategy','dc1':3}"
        )
        store.session.set_keyspace("warehouse")
        for path in sorted(Path("migrations").glob("*.cql")):
            version = int(path.name.split("_")[0])
            if version > 1 and store.one(
                "SELECT version FROM schema_migrations WHERE version=%s", (version,)
            ):
                continue
            for sql in path.read_text().split(";"):
                if sql.strip():
                    try:
                        store.execute(sql)
                    except Exception as exc:
                        if (
                            version != 2
                            or "conflicts with an existing column" not in str(exc)
                        ):
                            raise
            store.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(%s,toTimestamp(now()))",
                (version,),
            )
            log("migration_applied", version=version)
        store.execute(
            "INSERT INTO stream_clock(name,epoch_us) VALUES('warehouse-events',%s) IF NOT EXISTS",
            (time.time_ns() // 1000,),
        )
        for zone, capacity in [
            ("ZONE-A", 1000000),
            ("ZONE-B", 1000000),
            ("ZONE-C", 1000000),
            ("ZONE-SMALL", 10),
        ]:
            store.execute(
                "INSERT INTO zones(zone_id,capacity) VALUES(%s,%s) IF NOT EXISTS",
                (zone, capacity),
            )
        store.execute("INSERT INTO health_probe(id,value) VALUES('ready','ok')")
        log("bootstrap_complete", replication_factor=3)
    finally:
        store.close()


if __name__ == "__main__":
    retry(initialize)
