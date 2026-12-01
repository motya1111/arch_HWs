import json
import time
from datetime import datetime, timezone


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


def retry(fn, attempts=5):
    for n in range(attempts):
        try:
            return fn()
        except Exception as exc:
            log("retry", operation=fn.__name__, attempt=n + 1, error=type(exc).__name__)
            if n == attempts - 1:
                raise
            time.sleep(min(0.5 * 2**n, 5))
