import json
import os
from uuid import UUID
from cassandra import ConsistencyLevel
from cassandra.cluster import Cluster, ExecutionProfile, EXEC_PROFILE_DEFAULT
from cassandra.policies import DCAwareRoundRobinPolicy, FallthroughRetryPolicy
from cassandra.query import SimpleStatement, BatchStatement, BatchType, dict_factory


class Store:
    def __init__(self, keyspace="warehouse"):
        profile = ExecutionProfile(
            consistency_level=ConsistencyLevel.QUORUM,
            serial_consistency_level=ConsistencyLevel.LOCAL_SERIAL,
            row_factory=dict_factory,
            request_timeout=8,
            load_balancing_policy=DCAwareRoundRobinPolicy(local_dc="dc1"),
            retry_policy=FallthroughRetryPolicy(),
        )
        self.cluster = Cluster(
            os.getenv("CASSANDRA_HOSTS", "cassandra-1,cassandra-2,cassandra-3").split(
                ","
            ),
            protocol_version=4,
            execution_profiles={EXEC_PROFILE_DEFAULT: profile},
            connect_timeout=5,
        )
        self.on_write_error = None
        self.session = (
            self.cluster.connect(keyspace) if keyspace else self.cluster.connect()
        )

    def close(self):
        self.cluster.shutdown()

    def execute(self, query, params=()):
        try:
            return self.session.execute(query, params)
        except Exception:
            if self.on_write_error and (
                isinstance(query, BatchStatement)
                or str(query)
                .lstrip()
                .upper()
                .startswith(("INSERT", "UPDATE", "DELETE"))
            ):
                self.on_write_error()
            raise

    def one(self, query, params=()):
        return self.execute(query, params).one()

    def inventory(self, product, zone):
        row = self.one(
            "SELECT * FROM inventory_by_product_zone WHERE product_id=%s AND zone_id=%s",
            (product, zone),
        )
        return row or {
            "product_id": product,
            "zone_id": zone,
            "available_quantity": 0,
            "reserved_quantity": 0,
            "manual_reserved_quantity": 0,
            "last_event_timestamp": -1,
            "supplier_id": None,
        }

    def total(self, product):
        return self.one(
            "SELECT * FROM inventory_by_product WHERE product_id=%s", (product,)
        ) or {
            "product_id": product,
            "total_available": 0,
            "total_reserved": 0,
            "last_event_timestamp": -1,
            "supplier_id": None,
        }

    def write(self, plan):
        batch = BatchStatement(
            batch_type=BatchType.LOGGED, consistency_level=ConsistencyLevel.QUORUM
        )
        batch.is_idempotent = True
        for row in plan["rows"]:
            data = row["data"]
            cols = list(data)
            values = [UUID(data[c]) if c == "event_id" else data[c] for c in cols]
            sql = f"INSERT INTO {row['table']} ({','.join(cols)}) VALUES ({','.join(['%s'] * len(cols))}) USING TIMESTAMP %s"
            batch.add(SimpleStatement(sql), [*values, plan["write_timestamp_us"]])
        self.execute(batch)

    def get_plan(self, event_id):
        row = self.one("SELECT * FROM event_plans WHERE event_id=%s", (UUID(event_id),))
        return (
            {**json.loads(row["plan_json"]), "confirmed": bool(row.get("confirmed"))}
            if row
            else None
        )

    def save_plan(self, plan):
        self.execute(
            "INSERT INTO event_plans(event_id,fingerprint,plan_json,write_timestamp_us,confirmed,fault_fired) VALUES(%s,%s,%s,%s,false,false) IF NOT EXISTS",
            (
                UUID(plan["event_id"]),
                plan["fingerprint"],
                json.dumps(plan, sort_keys=True),
                plan["write_timestamp_us"],
            ),
        )
        return self.get_plan(plan["event_id"])

    def confirm(self, event_id):
        self.execute(
            "UPDATE event_plans SET confirmed=true WHERE event_id=%s", (UUID(event_id),)
        )
