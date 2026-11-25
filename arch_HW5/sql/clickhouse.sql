CREATE TABLE IF NOT EXISTS raw_events (
 event_id UUID, user_id String, movie_id String,
 event_type Enum8('VIEW_STARTED'=1,'VIEW_FINISHED'=2,'VIEW_PAUSED'=3,'VIEW_RESUMED'=4,'LIKED'=5,'SEARCHED'=6),
 timestamp DateTime64(3, 'UTC'),
 device_type Enum8('MOBILE'=1,'DESKTOP'=2,'TV'=3,'TABLET'=4),
 session_id String, progress_seconds Nullable(Int32),
 received_at DateTime64(6, 'UTC') DEFAULT now64(6)
) ENGINE=ReplacingMergeTree(received_at)
PARTITION BY toYYYYMM(timestamp) ORDER BY (toDate(timestamp), user_id, event_id);
CREATE VIEW IF NOT EXISTS events AS SELECT event_id,user_id,movie_id,event_type,timestamp,device_type,session_id,progress_seconds FROM raw_events FINAL;
CREATE TABLE IF NOT EXISTS kafka_events (
 event_id UUID, user_id String, movie_id String,
 event_type Enum8('VIEW_STARTED'=1,'VIEW_FINISHED'=2,'VIEW_PAUSED'=3,'VIEW_RESUMED'=4,'LIKED'=5,'SEARCHED'=6),
 timestamp DateTime64(3, 'UTC'),
 device_type Enum8('MOBILE'=1,'DESKTOP'=2,'TV'=3,'TABLET'=4),
 session_id String, progress_seconds Nullable(Int32)
) ENGINE=Kafka SETTINGS kafka_broker_list='kafka:9092',kafka_topic_list='movie-events',kafka_group_name='clickhouse-ingestion-v1',kafka_format='AvroConfluent',format_avro_schema_registry_url='http://schema-registry:8081',kafka_num_consumers=3,kafka_thread_per_consumer=1,kafka_flush_interval_ms=500,kafka_handle_error_mode='stream';
CREATE MATERIALIZED VIEW IF NOT EXISTS ingest_events TO raw_events AS SELECT event_id,user_id,movie_id,event_type,timestamp,device_type,session_id,progress_seconds FROM kafka_events WHERE length(_error)=0;
CREATE TABLE IF NOT EXISTS ingestion_errors (raw_message String,error String,received_at DateTime DEFAULT now()) ENGINE=MergeTree ORDER BY received_at;
CREATE MATERIALIZED VIEW IF NOT EXISTS capture_ingestion_errors TO ingestion_errors AS SELECT _raw_message AS raw_message,_error AS error FROM kafka_events WHERE length(_error)>0;
CREATE TABLE IF NOT EXISTS daily_metrics (date Date,metric LowCardinality(String),dimension String,value Nullable(Float64),computed_at DateTime64(6,'UTC'),version UInt64) ENGINE=ReplacingMergeTree(version) ORDER BY (date,metric,dimension);
CREATE VIEW IF NOT EXISTS latest_metrics AS SELECT date,metric,dimension,value,computed_at FROM daily_metrics FINAL;
CREATE TABLE IF NOT EXISTS retention_cohorts (cohort_date Date,day UInt8,cohort_size UInt64,returned UInt64,retention Nullable(Float64),as_of Date,version UInt64) ENGINE=ReplacingMergeTree(version) ORDER BY (cohort_date,day);
CREATE VIEW IF NOT EXISTS latest_cohorts AS SELECT cohort_date,day,cohort_size,returned,retention,as_of FROM retention_cohorts FINAL;
