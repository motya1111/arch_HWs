from pathlib import Path
import requests
from confluent_kafka.admin import AdminClient, NewTopic
from app.common import ch, pg, s3, retry, log


@retry
def initialize():
    admin = AdminClient({"bootstrap.servers": "kafka:9092"})
    futures = admin.create_topics(
        [
            NewTopic(
                "movie-events",
                num_partitions=3,
                replication_factor=1,
                config={"min.insync.replicas": "1"},
            )
        ]
    )
    for future in futures.values():
        try:
            future.result(15)
        except Exception as exc:
            if "TOPIC_ALREADY_EXISTS" not in str(exc):
                raise
    registry = "http://schema-registry:8081"
    response = requests.put(
        registry + "/config/movie-events-value",
        json={"compatibility": "BACKWARD"},
        timeout=10,
    )
    response.raise_for_status()
    schema = Path("schemas/movie-event-v1.avsc").read_text()
    response = requests.post(
        registry + "/subjects/movie-events-value/versions",
        json={"schemaType": "AVRO", "schema": schema},
        timeout=10,
    )
    response.raise_for_status()
    latest = requests.get(
        registry + "/subjects/movie-events-value/versions/latest", timeout=10
    )
    latest.raise_for_status()
    log(
        "schema_registered",
        schema_id=response.json()["id"],
        version=latest.json()["version"],
    )
    client = ch()
    for statement in Path("sql/clickhouse.sql").read_text().split(";"):
        if statement.strip():
            client.command(statement)
    client.close()
    with pg() as conn:
        conn.execute(Path("sql/postgres.sql").read_text())
    client = s3()
    if "movie-analytics" not in [b["Name"] for b in client.list_buckets()["Buckets"]]:
        client.create_bucket(Bucket="movie-analytics")
    log("bootstrap_complete")


if __name__ == "__main__":
    initialize()
