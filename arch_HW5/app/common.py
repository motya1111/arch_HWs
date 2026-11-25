import json
import os
import time
from datetime import datetime, timezone
from functools import wraps
import boto3
from botocore.config import Config
import clickhouse_connect
import psycopg


def log(event, **data):
    print(
        json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "event": event,
                **data,
            },
            default=str,
        ),
        flush=True,
    )


def retry(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        for attempt in range(3):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                log(
                    "retry",
                    operation=fn.__name__,
                    attempt=attempt + 1,
                    error=type(exc).__name__,
                )
                if attempt == 2:
                    raise
                time.sleep(0.25 * 2**attempt)

    return wrapped


def ch():
    return clickhouse_connect.get_client(
        host=os.getenv("CH_HOST", "clickhouse"),
        username="cinema",
        password="cinema_local",
        database="cinema",
        connect_timeout=5,
        send_receive_timeout=30,
    )


def pg():
    return psycopg.connect(
        os.getenv(
            "DATABASE_URL", "postgresql://cinema:cinema_local@postgres:5432/cinema"
        ),
        connect_timeout=5,
    )


def s3():
    return boto3.client(
        "s3",
        endpoint_url=os.getenv("S3_ENDPOINT", "http://s3:8333"),
        aws_access_key_id="cinema_local",
        aws_secret_access_key="cinema_local_secret",
        region_name="us-east-1",
        config=Config(
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=3,
            read_timeout=5,
            retries={"max_attempts": 1},
        ),
    )
