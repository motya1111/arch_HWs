# arch_HW5 — Online Cinema: Event Streaming + Analytics Pipeline

Объём работы — **9 баллов: пункты 1–7**. Один Kafka-брокер, 3 партиции; реплицируемый кластер из пункта 8 не реализован. Все сервисы, схема Avro, таблицы, bucket, datasource и dashboard инициализируются автоматически.

## Запуск

Нужен Docker Desktop с работающим движком и примерно 6 ГБ доступной Docker-памяти. Из корня репозитория:

```bash
cd arch_HW5
docker compose up --build -d --wait --wait-timeout 240
docker compose ps --all
```

`docker compose up --build` — тот же запуск с логами, терминал остаётся открытым. При первой сборке скачиваются образы и плагин Grafana. `bootstrap` должен завершиться с кодом 0; остальные постоянные компоненты работают. После появления демоданных подожди один цикл агрегации — по умолчанию 30 секунд.

| Компонент | Адрес |
|---|---|
| Movie Service / Swagger | http://localhost:8084/docs |
| Aggregation Service / Swagger | http://localhost:8086/docs |
| Schema Registry | http://localhost:8085/subjects/movie-events-value/versions/latest |
| ClickHouse HTTP | http://localhost:8125 |
| Grafana / dashboard | http://localhost:3005/d/cinema-analytics |
| S3 endpoint | http://localhost:9015 |

Grafana: `admin` / `cinema_local`. ClickHouse и PostgreSQL: `cinema` / `cinema_local`. S3 SDK использует локальные демонстрационные ключи `cinema_local` / `cinema_local_secret`; SeaweedFS работает в доверенной Compose-сети без отдельного IAM. Наружу порты привязаны к `127.0.0.1`. Это учебный стенд, не production-конфигурация безопасности.

## Архитектура

```mermaid
flowchart LR
  Client[HTTP client] --> Movie[Movie Service]
  Generator[Генератор синтетических событий] -->|JSON HTTP| Movie
  Movie -->|AvroConfluent / key user_id| Kafka[Kafka: movie-events, 3 partitions]
  Registry[Schema Registry: Avro v1] --- Movie
  Registry --- CH
  Kafka -->|Kafka Engine + Materialized View| CH[(ClickHouse raw_events)]
  CH -->|SQL aggregate functions| Aggregator[Aggregation Service]
  Aggregator -->|Материализация| CHMetrics[(ClickHouse daily_metrics / cohorts)]
  Aggregator -->|Идемпотентная запись| PG[(PostgreSQL metrics)]
  CHMetrics --> Grafana[Grafana dashboard]
  PG --> Export[Экспорт в Aggregation Service]
  Export --> S3[(SeaweedFS S3)]
```

Movie Service публикует события и не вычисляет метрики. ClickHouse сам читает Kafka; Python-consumer между ними отсутствует. Aggregation Service работает в отдельном контейнере и читает raw-события SQL-запросами из ClickHouse. PostgreSQL содержит готовые метрики и задания экспорта. Для S3 выбран совместимый SeaweedFS: условие допускает аналог MinIO, а его публичный образ доступен для ARM64 и AMD64.

## События и доставка

Контракт: [schemas/movie-event-v1.avsc](schemas/movie-event-v1.avsc). Все 8 полей из задания присутствуют. `event_id` — Avro string с logicalType UUID, `timestamp` — long с logicalType timestamp-millis, UTC; `event_type` и `device_type` — enum. Для просмотра обязателен неотрицательный `progress_seconds`, у `VIEW_STARTED` он равен 0; для поиска/лайка допускается null. В поиске `movie_id` — строковый идентификатор контекста, например `search`; отдельного фильма может не быть.

Bootstrap создаёт topic `movie-events` с 3 партициями и replication factor 1, регистрирует subject `movie-events-value` версии 1 и устанавливает BACKWARD compatibility. Повторный запуск с той же схемой не создаёт новую версию. Producer проверяет Pydantic-модель и исходную Avro-схему, затем записывает Confluent framing: magic byte + schema ID + Avro payload. ClickHouse получает схему по этому ID из Registry.

Ключ — `user_id`: события пользователя оказываются в одной партиции. Kafka сохраняет порядок публикации в партиции; задержанные HTTP-запросы не сортируются автоматически по event time. Продюсер использует `acks=all`, идемпотентный Kafka producer и до 5 retries с exponential backoff 200–2000 мс в пределах delivery timeout 10 с. HTTP 201 возвращается после delivery callback. Невалидное тело →422, ошибка/неизвестный результат публикации →503. При повторе нужно использовать прежний event_id.

Повтор HTTP-запроса всё ещё может создать несколько физических Kafka-записей. `ReplacingMergeTree` и view `events` с `FINAL` исключают их из расчётов по стабильному event_id. Контракт: повтор события имеет тот же payload, user_id и timestamp; исправления с тем же ID и другой датой не поддерживаются. Это at-least-once ingestion с дедупликацией чтения, не глобальная exactly-once доставка.

`raw_events`: партиционирование по месяцу UTC, сортировка по дню, пользователю и event_id. Это подходит для дневных выборок и когорт; цена `FINAL` и полного пересчёта допустима для учебного объёма. Ошибки декодирования Kafka попадают в `ingestion_errors`, а не останавливают весь поток. Kafka не используется как постоянная аналитическая таблица.

Генератор сначала создаёт небольшую историю за последние 9 дней, затем непрерывно добавляет сессии. Последовательность: начало →пауза →продолжение →завершение; время и progress не убывают, при продолжении после паузы progress сохраняется. Часть пользователей не завершает просмотр. Есть лайки, поиск и разные устройства. Исторические demo-event_id детерминированы, поэтому рестарт генератора не удваивает историю; live-сессии новые.

## Метрики

Запросы находятся в [app/analytics.py](app/analytics.py). Расчёт выполняется в ClickHouse с `uniqExact`, `avgIf`, `countIf`, `min`, группировками и JOIN; Python переносит готовые результаты между хранилищами.

| Метрика | Определение |
|---|---|
| `dau` | Уникальные user_id с любым событием за UTC-день |
| `avg_watch_seconds` | Средний progress_seconds у VIEW_FINISHED за день; без завершений null |
| `top_movie_views` | Топ-10 фильмов по VIEW_STARTED за день, tie-break по movie_id |
| `view_conversion` | Число VIEW_FINISHED / число VIEW_STARTED за день; без стартов null |
| `retention_d1`, `retention_d7` | Процент пользователей когорты, вернувшихся с событием просмотра ровно через 1/7 дней |

Конверсия здесь — отношение событий в одном дне по условию задания, не доля уникальных сессий. Если завершение пересекло полночь, значение может превысить 1. Средний progress — требуемая метрика, не реальное время между START/FINISH.

Когорта — дата первого VIEW_STARTED пользователя во всей сохранённой истории. Возврат — любое VIEW_* событие в соответствующий UTC-день; поиск/лайк не считаются возвращением к просмотру. Day 0=100%. Дни Day 0…7 материализованы в `retention_cohorts`; будущие дни — null. Поэтому D1/D7 хранятся под **датой когорты**, а не датой возврата. Cohort heatmap использует уже готовые агрегаты, запрос определения первых просмотров находится в COHORT_SQL.

После каждого расчёта данные записываются в ClickHouse `daily_metrics` и `retention_cohorts`; view `latest_metrics`/`latest_cohorts` выбирает актуальные версии. Затем PostgreSQL транзакционно заменяет метрики даты: первичный ключ `(date, metric, dimension)` не допускает дублей. Для фильмов dimension=movie_id. Исчезнувший из топа фильм получает null в старой ClickHouse-строке и удаляется из актуального PostgreSQL-топа. Несозревший retention хранится как SQL NULL.

Пересчёты сериализованы PostgreSQL advisory lock, SQL-параметры не собираются из непроверенного ввода. Между ClickHouse и PostgreSQL общей транзакции нет: при сбое возможен временный разный снимок. Повторный расчёт безопасен и восстанавливает соответствие. Запись PostgreSQL повторяется до 3 раз с backoff и JSON-логами.

Планировщик пересчитывает сегодня и 8 предыдущих дней каждые `AGGREGATION_INTERVAL_SECONDS` (по умолчанию 30). Когортная матрица строится по всей истории. Это покрывает созревание D7 и небольшое опоздание событий. Для более старых запоздавших событий дату пересчитывают вручную. При больших объёмах нужны инкрементальные агрегаты и иной режим истории; здесь намеренно выбран простой полный SQL-пересчёт.

## Grafana и экспорт

Dashboard автоматически provisioned из [grafana/dashboards/cinema.json](grafana/dashboards/cinema.json). Cohort heatmap выполнен таблицей с цветной заливкой ячеек: строки — даты когорт, столбцы — Day 0…7, значения — проценты. Дополнительные панели: DAU, конверсия, топ фильмов и средний progress. Все запросы читают материализованные агрегаты, не raw-события. Datasource — официальный ClickHouse plugin.

Экспорт — модуль Aggregation Service. Он читает только PostgreSQL и пишет JSON со всеми метриками даты, dimension и computed_at:

```text
s3://movie-analytics/daily/YYYY-MM-DD/aggregates.json
```

После каждого успешного пересчёта создаётся PENDING export job. Планировщик выгружает прошедшие дни и повторяет PENDING jobs; вчерашняя дата проверяется каждый цикл, поэтому ежедневный экспорт работает без отдельного cron. Сегодня можно выгрузить вручную. Одинаковая дата перезаписывает один ключ без версионирования bucket. Ошибка S3 →3 попытки, лог и PENDING; следующий цикл повторит. Если недоступен сам PostgreSQL, цикл завершается ошибкой и повторяется по расписанию, без ложного DONE. Неуспешный ручной запрос можно безопасно повторить с той же датой.

## Ручная демонстрация

```bash
sh scripts/demo.sh
```

Команда пересчитывает вчера, показывает SELECT raw-событий из ClickHouse и метрик PostgreSQL, запускает экспорт и читает JSON-объект из S3. Python на Mac для этого не нужен.

Swagger Movie: `POST /events` →Try it out →JSON →Execute. Пример:

```json
{
  "event_id": "00000000-0000-0000-0000-000000000501",
  "user_id": "demo-manual-user",
  "movie_id": "movie-1",
  "event_type": "VIEW_STARTED",
  "timestamp": "2026-11-25T10:00:00Z",
  "device_type": "MOBILE",
  "session_id": "manual-session",
  "progress_seconds": 0
}
```

Для актуальных графиков замени timestamp текущим UTC-временем. `progress_seconds=-1` или неизвестный enum →422. Swagger Aggregation: `POST /recalculate?date=YYYY-MM-DD`, `POST /export?date=YYYY-MM-DD`. Дата из будущего →400. Если агрегатов для экспорта нет →404.

Ручные SELECT:

```bash
docker compose exec clickhouse clickhouse-client --user cinema --password cinema_local --database cinema --query 'SELECT * FROM latest_metrics ORDER BY date DESC,metric LIMIT 20'
docker compose exec clickhouse clickhouse-client --user cinema --password cinema_local --database cinema --query 'SELECT * FROM latest_cohorts ORDER BY cohort_date DESC,day LIMIT 24'
docker compose exec postgres psql -U cinema -d cinema -c 'SELECT * FROM export_jobs ORDER BY date DESC;'
```

## Автоматическая проверка

```bash
sh scripts/test.sh
```

Тесты поднимают изолированный проект `arch-hw5-test` с отдельными volumes и портами, без генератора и фонового scheduler. Они проверяют реальный HTTP →Avro →Kafka →Kafka Engine →ClickHouse, 3 партиции, Registry v1, ошибки валидации, дедупликацию, точные значения метрик, Day 0…7, повторный пересчёт, PostgreSQL →S3 и повторный экспорт. Отдельно проверяется PENDING/retry при ошибке S3 и запросы всех панелей через Grafana datasource API.

По завершении удаляется только тестовое окружение с его volumes. Рабочее не очищается. Логи тестовых контейнеров сохраняются в `/tmp/arch-hw5-test.log`. Повторный запуск не требует ручной очистки. Для изменения портов/интервала скопируй `.env.example` в `.env`; без него работают значения по умолчанию.

Локальная проверка 25.11.2026: **17 интеграционных/проверочных тестов прошли** на реальных контейнерах; повторный прогон также завершился успешно. Проверены точные метрики, все поля события с миллисекундами, данные heatmap через Grafana API и повторяемость S3-экспорта.

## Соответствие критериям

| Пункт | Реализация |
|---|---|
| 1 — схема/topic | Avro v1, Schema Registry, BACKWARD, 3 партиции, key user_id |
| 2 — producer | HTTP, двойная валидация, генератор, acks=all, retries/backoff, JSON-логи |
| 3 — ingestion | Kafka Engine, ReplacingMergeTree, Materialized View, error table |
| 4 — интеграционный тест | scripts/test.sh, реальные Kafka/ClickHouse, проверка полей |
| 5 — все метрики, 3 балла | Отдельный сервис, SQL ClickHouse, расписание/ручной запуск, материализация, PostgreSQL и retries |
| 6 — Grafana | ClickHouse datasource, cohort heatmap Day 0…7 +4 панели |
| 7 — S3 | SeaweedFS, все метрики JSON, путь по дате, расписание/ручной вызов, overwrite/retry |
| 8 — кластер Kafka | Не входит в выбранный объём; один broker, RF=1 |

Миграции применяет bootstrap при каждом старте: идемпотентный DDL ClickHouse/PostgreSQL и запись версии PostgreSQL в schema_migrations. Конфиги и образы закреплены по версиям. Health checks установлены у постоянных инфраструктурных/API-компонентов; bootstrap — конечная init-задача, generator — вспомогательный процесс.

Остановка с сохранением данных:

```bash
docker compose down
```

Источники интеграций: [ClickHouse AvroConfluent](https://clickhouse.com/docs/interfaces/formats/AvroConfluent), [Confluent Docker/KRaft](https://docs.confluent.io/platform/current/installation/docker/config-reference.html), [Grafana ClickHouse datasource](https://grafana.com/docs/plugins/grafana-clickhouse-datasource/latest/configure/), [SeaweedFS](https://github.com/seaweedfs/seaweedfs).
