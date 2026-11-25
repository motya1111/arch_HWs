import json
import time
from datetime import datetime, timezone, timedelta
from app.common import ch, pg, s3, retry, log


COHORT_SQL = """
WITH first_views AS (
 SELECT user_id,min(toDate(timestamp)) AS cohort_date FROM events
 WHERE event_type='VIEW_STARTED' AND toDate(timestamp)<={as_of:Date} GROUP BY user_id
), activity AS (
 SELECT DISTINCT user_id,toDate(timestamp) AS active_date,toUInt8(1) AS active FROM events
 WHERE event_type IN ('VIEW_STARTED','VIEW_FINISHED','VIEW_PAUSED','VIEW_RESUMED') AND toDate(timestamp)<={as_of:Date}
)
SELECT f.cohort_date,toUInt8(n.number) AS day,uniqExact(f.user_id) AS cohort_size,
 uniqExactIf(f.user_id,a.active=1) AS returned,
 if(addDays(f.cohort_date,day)>{as_of:Date},NULL,100.0*returned/cohort_size) AS retention
FROM first_views f CROSS JOIN numbers(8) n
LEFT JOIN activity a ON f.user_id=a.user_id AND a.active_date=addDays(f.cohort_date,n.number)
GROUP BY f.cohort_date,day ORDER BY f.cohort_date,day
"""


@retry
def save_postgres(day, rows, computed):
    with pg() as conn:
        conn.execute("DELETE FROM metrics WHERE date=%s", (day,))
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO metrics(date,metric,dimension,value,computed_at) VALUES(%s,%s,%s,%s,%s)",
                [(day, m, d, v, computed) for m, d, v in rows],
            )
        conn.execute(
            "INSERT INTO export_jobs(date,state) VALUES(%s,'PENDING') ON CONFLICT(date) DO UPDATE SET state='PENDING',last_error=NULL,updated_at=now()",
            (day,),
        )


@retry
def export(day):
    with pg() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(50500)")
        rows = conn.execute(
            "SELECT date,metric,dimension,value,computed_at FROM metrics WHERE date=%s ORDER BY metric,dimension",
            (day,),
        ).fetchall()
        if not rows:
            raise ValueError("No aggregates for date")
        payload = [
            dict(zip(["date", "metric", "dimension", "value", "computed_at"], row))
            for row in rows
        ]
        body = json.dumps(
            payload, default=str, ensure_ascii=False, allow_nan=False
        ).encode()
        key = f"daily/{day}/aggregates.json"
        s3().put_object(
            Bucket="movie-analytics", Key=key, Body=body, ContentType="application/json"
        )
        conn.execute(
            "INSERT INTO export_jobs(date,state,attempts) VALUES(%s,'DONE',1) ON CONFLICT(date) DO UPDATE SET state='DONE',attempts=export_jobs.attempts+1,last_error=NULL,updated_at=now()",
            (day,),
        )
    log("export_complete", date=day, key=key, rows=len(rows))
    return {"key": key, "rows": len(rows)}


def run_export(day):
    try:
        return export(day)
    except Exception as exc:
        log("export_failed", date=day, error=type(exc).__name__)
        try:
            with pg() as conn:
                conn.execute(
                    "INSERT INTO export_jobs(date,state,attempts,last_error) VALUES(%s,'PENDING',1,%s) ON CONFLICT(date) DO UPDATE SET state='PENDING',attempts=export_jobs.attempts+1,last_error=EXCLUDED.last_error,updated_at=now()",
                    (day, type(exc).__name__),
                )
        except Exception:
            log("export_pending_write_failed", date=day)
        raise


def recalculate(day):
    started = time.monotonic()
    log("aggregation_started", date=day)
    client = ch()
    try:
        with pg() as lock:
            lock.execute("SELECT pg_advisory_lock(50500)")
            try:
                now = datetime.now(timezone.utc)
                version = time.time_ns() // 1000
                as_of = now.date()
                values = client.query(
                    """SELECT count(),uniqExact(user_id),
                    if(countIf(event_type='VIEW_FINISHED')=0,NULL,avgIf(progress_seconds,event_type='VIEW_FINISHED')),
                    if(countIf(event_type='VIEW_STARTED')=0,NULL,toFloat64(countIf(event_type='VIEW_FINISHED'))/countIf(event_type='VIEW_STARTED'))
                    FROM events WHERE toDate(timestamp)={day:Date}""",
                    parameters={"day": day},
                ).first_row
                top = client.query(
                    "SELECT movie_id,countIf(event_type='VIEW_STARTED') AS views FROM events WHERE toDate(timestamp)={day:Date} GROUP BY movie_id HAVING views>0 ORDER BY views DESC,movie_id LIMIT 10",
                    parameters={"day": day},
                ).result_rows
                cohorts = client.query(
                    COHORT_SQL, parameters={"as_of": as_of}
                ).result_rows
                rows = [
                    ("dau", "", float(values[1])),
                    ("avg_watch_seconds", "", values[2]),
                    ("view_conversion", "", values[3]),
                ]
                rows.extend(
                    ("top_movie_views", movie, float(views)) for movie, views in top
                )
                lookup = {(c, d): v for c, d, size, returned, v in cohorts}
                rows.extend(
                    (f"retention_d{n}", "", lookup.get((day, n))) for n in (1, 7)
                )
                old = client.query(
                    "SELECT dimension FROM latest_metrics WHERE date={day:Date} AND metric='top_movie_views'",
                    parameters={"day": day},
                ).result_rows
                current = {d for m, d, v in rows if m == "top_movie_views"}
                ch_rows = rows + [
                    ("top_movie_views", d, None) for (d,) in old if d not in current
                ]
                client.insert(
                    "daily_metrics",
                    [(day, m, d, v, now, version) for m, d, v in ch_rows],
                    column_names=[
                        "date",
                        "metric",
                        "dimension",
                        "value",
                        "computed_at",
                        "version",
                    ],
                )
                cohort_keys = {(row[0], row[1]) for row in cohorts}
                previous = client.query(
                    "SELECT cohort_date,day FROM latest_cohorts"
                ).result_rows
                cohorts += [
                    (c, d, 0, 0, None) for c, d in previous if (c, d) not in cohort_keys
                ]
                if cohorts:
                    client.insert(
                        "retention_cohorts",
                        [(*row, as_of, version) for row in cohorts],
                        column_names=[
                            "cohort_date",
                            "day",
                            "cohort_size",
                            "returned",
                            "retention",
                            "as_of",
                            "version",
                        ],
                    )
                save_postgres(day, rows, now)
                log(
                    "aggregation_complete",
                    date=day,
                    processed=values[0],
                    metrics=len(rows),
                    duration_ms=round((time.monotonic() - started) * 1000, 2),
                )
                return {"date": day, "processed": values[0], "metrics": len(rows)}
            finally:
                lock.execute("SELECT pg_advisory_unlock(50500)")
    finally:
        client.close()


def cycle():
    today = datetime.now(timezone.utc).date()
    for offset in range(9):
        recalculate(today - timedelta(days=offset))
    with pg() as conn:
        days = [
            row[0]
            for row in conn.execute(
                "SELECT date FROM export_jobs WHERE state='PENDING' AND date<%s ORDER BY date",
                (today,),
            ).fetchall()
        ]
    if today - timedelta(days=1) not in days:
        days.append(today - timedelta(days=1))
    for day in days:
        try:
            run_export(day)
        except Exception:
            pass
