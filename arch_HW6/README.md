# HW6 — Smart Warehouse

Событийное управление складом: Python 3.11, FastAPI, Kafka, Avro + Schema Registry, Cassandra из трёх нод, Prometheus и Grafana. Реализованы все 10 пунктов задания.

## Запуск

Нужны Docker Desktop / Docker Engine с Compose v2. Для всего стенда рекомендуется выделить Docker 8 ГБ памяти. Другие тяжёлые учебные стенды лучше остановить. Первый запуск скачивает образы и последовательно формирует кластер Cassandra; это занимает несколько минут.

Из корня репозитория:

```bash
cd arch_HW6
docker compose up --build -d --wait --wait-timeout 480
docker compose ps
curl -i http://localhost:8088/health
```

`bootstrap` должен завершиться с кодом `0`: он создаёт топики, регистрирует схемы, применяет миграции и заполняет справочник зон. Для остальных сервисов ожидается `running`, для сервисов с healthcheck — `healthy`. Команда без `-d` продолжает показывать логи после успешного запуска — ждать её завершения не нужно.

| Компонент | Адрес |
|---|---|
| WMS: отправка событий через Swagger | http://localhost:8087/docs |
| Consumer: чтение состояния через Swagger | http://localhost:8088/docs |
| Readiness и метрики consumer | http://localhost:8088/health, http://localhost:8088/metrics |
| Schema Registry | http://localhost:8089/subjects/warehouse-events-value/versions |
| Prometheus: запросы и алерты | http://localhost:9096 |
| Grafana: готовый dashboard Smart Warehouse | http://localhost:3006/d/warehouse-state/ |

Grafana: логин `admin`, пароль `warehouse_local`. Порты привязаны к localhost. Это локальный учебный стенд без пользовательской авторизации. Необязательные настройки портов находятся в `.env.example`; копировать его для запуска не требуется.

```bash
docker compose logs -f consumer
docker compose stop
```

Обычная остановка сохраняет Kafka и Cassandra в Docker volumes. Полный сброс **данных этого задания**, только если они больше не нужны:

```bash
docker compose down -v
```

## Архитектура

```mermaid
flowchart LR
    User[Swagger / curl] --> WMS[WMS API]
    Generator[Генератор: все 8 типов] --> WMS
    WMS -->|Avro, key=main| Kafka[Kafka: warehouse-events]
    Registry[Schema Registry: V1 / V2] -.-> WMS
    Registry -.-> Consumer[Stateful Consumer]
    Kafka --> Consumer
    Consumer -->|QUORUM, LOGGED BATCH| Cassandra[Cassandra: 3 nodes, RF=3]
    Consumer -->|Ошибки предметной области| DLQ[Kafka: warehouse-events-dlq]
    Consumer --> Metrics[/health и /metrics]
    Kafka --> Lag[Независимый lag exporter]
    Metrics --> Prometheus
    Lag --> Prometheus
    Prometheus --> Grafana
```

`generator` раз в 30 секунд отправляет полный цикл на новом SKU; поэтому после запуска сразу появляются данные и метрики. Для ручной демонстрации его можно остановить: `docker compose stop generator`.

Поддерживается один склад `warehouse_id=main`. В топике три партиции, но WMS всегда использует ключ `main`: все операции склада последовательно попадают в одну партицию. Это сознательный обмен пропускной способности на простой порядок обновления остатков, вместимости общих зон и заказов с несколькими товарами. Добавление consumer не ускорит этот склад. Масштабирование на несколько складов потребует включить warehouse_id в ключи Cassandra и разделить порядок обработки по складам. Увеличивать число партиций существующего топика без миграции нельзя.

## Соответствие критериям

| Пункт | Реализация | Проверка |
|---|---|---|
| 1. Kafka и at-least-once | `app/consumer.py`: группа `warehouse-state-consumer`, оба auto-флага отключены, синхронный commit после записи / подтверждённой DLQ | Рестарт после записи до commit, возобновление с committed offset |
| 2. Модель Cassandra | `migrations/001_state.cql`: три представления остатков, заказы, аудит и служебные таблицы | Настоящие SELECT, сверка представлений |
| 3. Все события | `app/domain.py`: восемь типов, проверка остатков и вместимости | Полный цикл, ошибки и отсутствие частичных бизнес-изменений |
| 4. Идемпотентность | `processed_events` + неизменяемый план `event_plans` по event_id | Дубликат и аварийный рестарт не увеличивают остаток повторно |
| 5. Денормализация | Один `BatchStatement(LOGGED, QUORUM)` на событие | Совпадение трёх таблиц, восстановление незавершённого плана |
| 6. Нарушение порядка | Timestamp-watermark товара; старое событие получает `STALE` | 100 → отгрузка 20 → поздняя приёмка 50: остаётся 80 |
| 7. DLQ | `warehouse-events-dlq`, полное событие, исходные bytes/headers и метаданные | quantity=-5, чтение DLQ, затем успешное событие |
| 8. Кластер | Cassandra-1/2/3, NetworkTopologyStrategy dc1=3, read/write QUORUM | Отказ одной ноды, сравнение ONE/QUORUM/ALL, восстановление |
| 9. Мониторинг | Четыре обязательные метрики, readiness, provisioned dashboard, алерты | Остановка consumer, рост lag, FIRING, восстановление до lag=0 |
| 10. Эволюция | Две Avro-схемы, BACKWARD, явные ветки V1/V2, миграция supplier_id | В одном топике V1 → null, V2 → SUP-001 |

## Модель данных и запросы

В Cassandra таблицы соответствуют сценариям чтения. JOIN, `ALLOW FILTERING` и Cassandra counters не используются.

| Таблица | Partition key | Clustering key | Назначение |
|---|---|---|---|
| inventory_by_product_zone | product_id | zone_id | Остаток товара в одной зоне или во всех его зонах |
| inventory_by_product | product_id | — | Готовая сумма доступного и зарезервированного по всем зонам |
| inventory_by_zone | zone_id | product_id | Все товары в конкретной зоне |
| event_history_by_product | (product_id, event_day) | event_timestamp DESC, event_id ASC | Аудит товара за день; дневной bucket ограничивает рост партиции |
| orders_by_id | order_id | — | Статус и сохранённые позиции заказа |
| products_by_id / zones | product_id / zone_id | — | SKU товара и вместимость зоны |
| zone_state | zone_id | — | Общее занятое место: доступное + зарезервированное |
| processed_events | event_id | — | Fingerprint, результат, исходное событие и Kafka offset |
| event_plans | event_id | — | Неизменяемый план абсолютных записей и подтверждение выполнения |
| stream_clock / schema_migrations / health_probe | name / version / id | — | Логические timestamps, применённые миграции, проверка QUORUM |

```sql
SELECT * FROM inventory_by_product_zone WHERE product_id='SKU-001' AND zone_id='ZONE-A';
SELECT * FROM inventory_by_product_zone WHERE product_id='SKU-001';
SELECT * FROM inventory_by_product WHERE product_id='SKU-001';
SELECT * FROM inventory_by_zone WHERE zone_id='ZONE-A';
SELECT * FROM event_history_by_product WHERE product_id='SKU-001' AND event_day='2026-12-01';
```

`inventory_by_product` содержит агрегат, а список зон товара находится в `inventory_by_product_zone`. Идентификатор товара одновременно используется как его SKU. Зоны A/B/C имеют вместимость 1 000 000 единиц, ZONE-SMALL — 10 для проверки границы. Изменение справочников через отдельный CRUD в задание не входит.

## Семантика обработки и восстановление

1. Consumer декодирует Avro, проверяет ключ Kafka и event_id в `processed_events`.
2. Для нового события проверяет бизнес-правила и строит изменения в памяти. Невалидная позиция заказа не оставляет частичный резерв.
3. До изменения остатков сохраняет неизменяемый план абсолютных значений через `INSERT IF NOT EXISTS` в `event_plans`. LWT использует LOCAL_SERIAL, обычная запись — QUORUM.
4. Одним **LOGGED BATCH** записывает все затронутые представления, агрегаты, занятость зон, заказ, аудит и маркер обработки.
5. После успешного ответа Cassandra подтверждает план, затем синхронно коммитит Kafka offset. `/events/{id}` отдаёт `202 APPLYING` для ещё не подтверждённого плана и `200` для завершённого.

Если процесс падает после записи, но до commit, Kafka доставляет сообщение снова. Consumer использует сохранённый план, а не заново прибавляет quantity к уже обновлённому остатку. При неизвестном результате записи повторяет те же абсолютные значения с тем же Cassandra timestamp. После подтверждения дубликат пропускается. Повторный event_id с другим содержимым отправляется в DLQ как `EVENT_ID_CONFLICT`.

Логический timestamp записи равен сохранённой эпохе потока + offset. При повторе старого плана его записи не перекрывают более поздние события. Это опирается на единственную рабочую партицию склада, неизменность топика и отсутствие других писателей в таблицы состояния. Удалять Kafka-топик, оставляя прежнее состояние Cassandra, нельзя: полный сброс выполняется совместно через `docker compose down -v`.

**Граница гарантии BATCH:** Cassandra logged batch обеспечивает атомарное завершение набора мутаций, в том числе через batchlog replay. Он не даёт SQL-изоляцию чтения нескольких партиций: во время незавершённого batch внешнее чтение может увидеть часть изменений. Представления сверяются после подтверждения обработки; endpoint статуса не объявляет незавершённый план готовым. Решение не заявляет распределённую транзакцию Kafka + Cassandra или exactly-once доставку. Повторная доставка безопасна для состояния.

Ошибка предметной области отправляется в DLQ; offset подтверждается только после Kafka acknowledgement DLQ. При падении между публикацией DLQ и commit там возможен повтор; `(topic, partition, offset)` позволяет его распознать. Временная недоступность Cassandra не превращает валидное событие в DLQ: consumer повторяет попытку и не продвигает offset. Позднейшие сообщения этой партиции ожидают восстановления.

## Правила событий

| Тип | Изменение |
|---|---|
| PRODUCT_RECEIVED | available += quantity |
| PRODUCT_SHIPPED | available -= quantity; недостаток → DLQ |
| PRODUCT_MOVED | available -= quantity в from_zone_id, += quantity в to_zone_id |
| PRODUCT_RESERVED | available -= quantity, reserved += quantity |
| PRODUCT_RELEASED | reserved -= quantity, available += quantity |
| INVENTORY_COUNTED | available = counted_quantity; reserved сохраняется |
| ORDER_CREATED | Статус CREATED, резерв всех позиций |
| ORDER_COMPLETED | Статус COMPLETED, reserved -= количество заказа; available сохраняется |

Свободный резерв `PRODUCT_RESERVED` учитывается отдельно от резерва созданных заказов: `PRODUCT_RELEASED` не может забрать резерв другого заказа. Повторяющиеся позиции `(product_id, zone_id)` заказа объединяются. Вместимость проверяется по сумме доступного и зарезервированного всех товаров зоны.

Проверка порядка — timestamp UTC с точностью миллисекунды. Событие применяется, только если его время **строго новее** watermark каждого затронутого товара. Старое или равное время → `STALE`, остатки не меняются, результат аудируется и offset коммитится. Для заказа с несколькими товарами принимается либо всё событие, либо ничего. Это выбранная в условии стратегия игнорирования поздних событий, без буферизации и пересчёта прошлого. Поэтому реально запоздавшая приёмка тоже игнорируется: для иной бизнес-семантики понадобилась бы другая модель порядка.

## Проверка вручную

Быстрая демонстрация сценариев 1–5 и 8 с настоящими SELECT:

```bash
sh scripts/demo.sh
```

Скрипт каждый раз создаёт уникальные SKU, показывает базовый цикл, повтор event_id, три представления, позднее событие с итогом 80, V1/V2 и полное сообщение DLQ. При нарушении ожидания завершается с ошибкой.

Для запроса через Swagger открыть WMS `/docs` → POST `/events` → Try it out, `schema_version=2`, вставить:

```json
{
  "event_id": "60000000-0000-4000-8000-000000000001",
  "event_type": "PRODUCT_RECEIVED",
  "product_id": "SKU-001",
  "zone_id": "ZONE-A",
  "quantity": 100,
  "timestamp": "2026-12-01T12:00:00Z"
}
```

Нажать Execute. `201` означает, что Kafka подтвердила публикацию, а не что consumer уже записал состояние. Затем открыть consumer `/docs` → GET `/events/{event_id}` и GET `/inventory/products/{product_id}/zones/{zone_id}`. После обработки доступно 100. Повторить ровно тот же JSON — останется 100. Для новой операции использовать новый event_id и более поздний timestamp.

Базовый цикл из условия для того же товара: `PRODUCT_RESERVED` 30 → A 70/30; `PRODUCT_MOVED` 20 из A в B → A 50/30, B 20/0; `PRODUCT_SHIPPED` 10 из A → A 40/30; `ORDER_CREATED` с позицией 15 → A 25/45; `ORDER_COMPLETED` → A 25/30. Для создания заказа передать `order_id` и `items=[{"product_id":"SKU-001","zone_id":"ZONE-A","quantity":15}]`; для завершения тот же order_id. У каждой операции новый event_id и возрастающее время.

Показать БД, а не только HTTP:

```bash
docker compose exec cassandra-1 cqlsh
```

```sql
CONSISTENCY QUORUM;
USE warehouse;
SELECT * FROM inventory_by_product_zone WHERE product_id='SKU-001';
SELECT * FROM inventory_by_product WHERE product_id='SKU-001';
SELECT * FROM inventory_by_zone WHERE zone_id='ZONE-A' AND product_id='SKU-001';
SELECT * FROM orders_by_id WHERE order_id='ORDER-001';
```

Для DLQ отправить новое событие PRODUCT_SHIPPED с `quantity=-5`. WMS намеренно допускает отрицательное количество на структурном уровне, чтобы consumer проверил бизнес-правило и отправил событие в DLQ. Неизвестный тип, неправильный UUID и timestamp без часового пояса отклоняются самим HTTP API с `422`.

```bash
docker compose exec -T kafka kafka-console-consumer --bootstrap-server kafka:9092 --topic warehouse-events-dlq --from-beginning --max-messages 1 --timeout-ms 10000
```

### Кластер и consistency levels — сценарий 6

```bash
docker compose exec cassandra-1 nodetool status
docker compose stop cassandra-2
```

Отправить новую операцию через WMS: consumer продолжает работать с двумя живыми репликами. Затем в `cqlsh` последовательно выполнить SELECT существующего товара с `CONSISTENCY ONE;`, `CONSISTENCY QUORUM;`, `CONSISTENCY ALL;`. Первые два проходят, ALL не получает три ответа и завершается ошибкой. После опыта:

```bash
docker compose start cassandra-2
docker compose exec cassandra-1 nodetool status
```

Дождаться трёх строк `UN`. Чтение и запись используют QUORUM = 2 из 3. Пересечение R + W > RF даёт актуальное чтение успешно подтверждённых значений отдельной записи; один отказ переносится. ONE быстрее и доступнее, но может прочитать отставшую реплику. ALL требует все три и теряет доступность при одном отказе. Это не превращает несколько SELECT в изолированную транзакцию. При потере двух нод readiness = 503, событие ожидает восстановления кворума.

### Метрики и алерт — сценарий 7

```bash
curl -i http://localhost:8088/health
curl http://localhost:8088/metrics
docker compose stop consumer
```

Генератор продолжает публиковать события. Или вручную отправить 10 событий в WMS. В Prometheus выполнить `sum(consumer_lag{job="warehouse-lag"})`: значение растёт. На странице Alerts появятся `WarehouseConsumerDown` и, после превышения lag > 5 в течение 5 секунд, `WarehouseConsumerLagHigh` со статусом FIRING. Доставка уведомлений во внешний канал не настраивается.

```bash
docker compose start consumer
```

Lag возвращается к нулю после обработки. Обязательные метрики доступны на `/metrics` самого consumer. Дополнительный `lag-exporter` независимо читает latest и committed offsets, не подписывается на сообщения и не участвует в rebalance. Поэтому lag виден даже при полностью остановленном consumer. Dashboard использует его для lag и consumer для throughput, write errors и p95 времени обработки.

`events_processed_total{event_type}` считает успешно применённые события; дубликаты и устаревшие имеют отдельный `events_ignored_total{reason}`. `cassandra_write_errors_total` растёт при ошибках INSERT/UPDATE/DELETE/BATCH, а не при ошибке чтения, обнаруженной до попытки записи. Время обработки наблюдается для каждой попытки, включая неудачную. Счётчики Prometheus сбрасываются при рестарте процесса; dashboard использует rate/increase.

### Схемы V1/V2 — сценарий 8

```bash
curl http://localhost:8089/subjects/warehouse-events-value/versions
curl http://localhost:8089/subjects/warehouse-events-value/versions/1
curl http://localhost:8089/subjects/warehouse-events-value/versions/2
curl http://localhost:8089/config/warehouse-events-value
```

Схема `WarehouseEvent` содержит enum всех восьми типов. V2 добавляет `supplier_id` типа `["null","string"]` с `default: null`; framing Confluent содержит magic byte и schema ID. Стратегия BACKWARD: новый reader понимает старые сообщения. Bootstrap регистрирует V1, проверяет совместимость V2 с V1 и регистрирует V2. Миграция `002_supplier.cql` добавляет колонку в представления и аудит. `app/codec.py` явно различает версии.

В WMS Swagger отправить приёмку нового товара с `schema_version=1` без supplier_id, затем другого товара с `schema_version=2` и `supplier_id="SUP-001"`. В Cassandra у первого null, у второго SUP-001. Это метаданные последней приёмки, а не учёт партий поставщика.

Добавление следующей версии:

1. Сохранить существующие схемы; добавить V3 с новым необязательным полем и default. Проверить BACKWARD относительно V2 через `/compatibility/subjects/warehouse-events-value/versions/2`.
2. Добавить следующую CQL-миграцию для нового поля; bootstrap применит её до запуска сервисов.
3. Расширить регистрацию схем, выбор writer schema и явную ветку reader в codec; сначала обновить consumer с поддержкой старых версий.
4. Обновить WMS и план записи поля; только затем публиковать V3.
5. Добавить тест смешанного потока V1/V2/V3, проверить null/default старых событий и сохранение нового поля.

## Полная автоматическая проверка

Проверено локально 1 декабря 2026 года: **24 теста pytest прошли**, все пять групп отказных опытов завершились `PASS` на реальных Kafka и трёх нодах Cassandra.

На хосте нужны Docker Compose и Python 3 (только стандартная библиотека). Предварительно остановить обычный стенд, чтобы не держать два кластера Cassandra одновременно:

```bash
docker compose stop
sh scripts/test.sh
```

Скрипт создаёт отдельный проект `arch-hw6-test`, свои порты и volumes, собирает приложение, выполняет pytest на реальной инфраструктуре и пять групп отказных опытов:

- остановка одной ноды, продолжение обработки и ONE/QUORUM/ALL;
- потеря кворума, `503`, отсутствие commit, восстановление отложенного события;
- принудительное падение процесса после BATCH до commit, автоперезапуск, отсутствие двойного изменения;
- остановка consumer, накопление 10 событий, алерт FIRING, возобновление и lag=0;
- остановка Kafka, `503`, восстановление соединения.

Fault injection доступна только при `FAULTS_ENABLED=1`, тестовый скрипт включает её только в изолированном стенде. Тестовые volumes удаляются после завершения; логи сохраняются в `/tmp/arch-hw6-test.log`. Рабочие volumes не удаляются. После тестов обычный стенд запускается командой из начала README. В GitHub Actions используется тот же `scripts/test.sh`.

## Файлы

- `app/producer.py`, `generator.py`, `codec.py` — приём, генерация и сериализация событий.
- `app/consumer.py`, `domain.py`, `db.py` — доставка, правила склада, идемпотентность и Cassandra BATCH.
- `app/bootstrap.py`, `migrations/`, `schemas/` — автоматическая инициализация и эволюция.
- `app/metrics.py`, `lag_exporter.py`, `monitoring/` — метрики, алерты, готовый dashboard.
- `tests/`, `scripts/` — E2E, SELECT и воспроизводимые проверки отказов.

Служебные записи идемпотентности хранятся без TTL, чтобы старый event_id не начал применяться повторно. Для промышленной эксплуатации понадобятся политика архивации, несколько Kafka brokers и резервное копирование; текущий RF=1 Kafka не переносит потерю диска единственного брокера. Cassandra RF=3 здесь проверяется на реальных трёх нодах. Кластер учебный, в одном Docker-хосте, поэтому не защищает от отказа всего компьютера.

Описание гарантий BATCH и consistency: [документация Cassandra CQL](https://cassandra.apache.org/doc/latest/cassandra/developing/cql/cql_singlefile.html). Формат схем и проверка BACKWARD: [Schema Registry compatibility](https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html).
