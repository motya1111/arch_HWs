import os
import random
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4, uuid5, NAMESPACE_URL
import requests
from app.common import log


def session_events(user, movie, day, device="MOBILE", finish=True, duration=120):
    session = str(uuid4())
    for kind, offset, progress in [
        ("VIEW_STARTED", 0, 0),
        ("VIEW_PAUSED", 30, 30),
        ("VIEW_RESUMED", 40, 30),
        ("VIEW_FINISHED", duration + 10, duration),
    ][: 4 if finish else 3]:
        yield {
            "event_id": str(uuid4()),
            "user_id": user,
            "movie_id": movie,
            "event_type": kind,
            "timestamp": (day + timedelta(seconds=offset)).isoformat(),
            "device_type": device,
            "session_id": session,
            "progress_seconds": progress,
        }
    if finish:
        yield {
            "event_id": str(uuid4()),
            "user_id": user,
            "movie_id": movie,
            "event_type": "LIKED",
            "timestamp": (day + timedelta(seconds=duration + 20)).isoformat(),
            "device_type": device,
            "session_id": session,
            "progress_seconds": None,
        }


def post(event):
    for attempt in range(5):
        try:
            response = requests.post("http://movie:8080/events", json=event, timeout=15)
            response.raise_for_status()
            return
        except requests.RequestException:
            if attempt == 4:
                raise
            time.sleep(0.25 * 2**attempt)


def seed():
    rng = random.Random(42)
    today = datetime.now(timezone.utc).date()
    count = 0
    for cohort_age in range(2, 10):
        cohort = today - timedelta(days=cohort_age)
        for user_number in range(12):
            user = f"demo-{cohort}-{user_number}"
            for age in range(min(7, cohort_age) + 1):
                if age and rng.random() > 0.65**age:
                    continue
                moment = datetime.combine(
                    cohort + timedelta(days=age), datetime.min.time(), timezone.utc
                ) + timedelta(hours=10)
                for event in session_events(
                    user,
                    f"movie-{user_number % 5 + 1}",
                    moment,
                    rng.choice(["MOBILE", "DESKTOP", "TV", "TABLET"]),
                    rng.random() > 0.2,
                    90 + user_number * 10,
                ):
                    event["session_id"] = str(
                        uuid5(NAMESPACE_URL, f"{user}/{moment.date()}")
                    )
                    event["event_id"] = str(
                        uuid5(
                            NAMESPACE_URL,
                            f"{event['session_id']}/{event['event_type']}",
                        )
                    )
                    post(event)
                    count += 1
    log("demo_seed_complete", events=count)


def stream():
    interval = max(0.1, float(os.getenv("GENERATOR_INTERVAL_SECONDS", "5")))
    while True:
        start = datetime.now(timezone.utc) - timedelta(seconds=150)
        events = list(
            session_events(
                f"live-{random.randrange(20)}", f"movie-{random.randrange(1, 6)}", start
            )
        )
        events.append(
            {
                **events[0],
                "event_id": str(uuid4()),
                "event_type": "SEARCHED",
                "timestamp": (start - timedelta(seconds=1)).isoformat(),
                "progress_seconds": None,
            }
        )
        for event in sorted(events, key=lambda x: x["timestamp"]):
            post(event)
        time.sleep(interval)


if __name__ == "__main__":
    if os.getenv("DEMO_SEED", "1") == "1":
        seed()
    stream()
