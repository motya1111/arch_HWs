import threading
from prometheus_client import Counter, Histogram, Gauge, CollectorRegistry
from confluent_kafka import Consumer, TopicPartition
from app.common import log


def registry():
    r = CollectorRegistry()
    return (
        r,
        Counter("events_processed_total", "Applied events", ["event_type"], registry=r),
        Histogram(
            "event_processing_duration_seconds",
            "Message processing duration",
            registry=r,
        ),
        Counter("cassandra_write_errors_total", "Failed Cassandra writes", registry=r),
        Counter("events_ignored_total", "Ignored events", ["reason"], registry=r),
    )


class Lag:
    def __init__(self, registry):
        self.metric = Gauge(
            "consumer_lag",
            "Latest offset minus committed offset",
            ["partition"],
            registry=registry,
        )
        self.client = Consumer(
            {
                "bootstrap.servers": "kafka:9092",
                "group.id": "warehouse-state-consumer",
                "enable.auto.commit": False,
                "enable.auto.offset.store": False,
            }
        )
        self.stop = threading.Event()
        self.worker = threading.Thread(target=self.loop, daemon=True)
        self.worker.start()

    def loop(self):
        while not self.stop.is_set():
            try:
                topic = self.client.list_topics("warehouse-events", timeout=2).topics[
                    "warehouse-events"
                ]
                parts = [
                    TopicPartition("warehouse-events", p) for p in topic.partitions
                ]
                committed = self.client.committed(parts, timeout=2)
                for p in committed:
                    low, high = self.client.get_watermark_offsets(
                        p, timeout=2, cached=False
                    )
                    self.metric.labels(str(p.partition)).set(
                        max(0, high - (p.offset if p.offset >= 0 else low))
                    )
            except Exception as exc:
                log("lag_query_failed", error=type(exc).__name__)
            self.stop.wait(2)

    def close(self):
        self.stop.set()
        self.worker.join(timeout=8)
        self.client.close()
