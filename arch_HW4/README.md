# arch_HW4 — Notification Platform

Архитектурное проектирование централизованной платформы уведомлений онлайн-банка. Это проект требований и RFC: реализация приложения заданием не предусмотрена.

Начать с [требований и архитектурных вопросов](docs/requirements.md), затем прочитать [RFC гарантированной доставки](docs/RFC-001.md). RFC сравнивает два варианта, содержит расчёты нагрузки, выбранное решение и ограничения гарантий.

## Диаграммы

Для каждого варианта подготовлены C4 Container и две sequence-диаграммы на PlantUML. SVG можно открыть в браузере без установки инструментов; `.puml` — редактируемый исходник.

| Вариант | C4 Container | Основной сценарий | Failover |
|---|---|---|---|
| A: RabbitMQ и воркеры — выбран | [SVG](docs/diagrams/a-container.svg) · [PlantUML](docs/diagrams/a-container.puml) | [SVG](docs/diagrams/a-success.svg) · [PlantUML](docs/diagrams/a-success.puml) | [SVG](docs/diagrams/a-failover.svg) · [PlantUML](docs/diagrams/a-failover.puml) |
| B: PostgreSQL и планировщик | [SVG](docs/diagrams/b-container.svg) · [PlantUML](docs/diagrams/b-container.puml) | [SVG](docs/diagrams/b-success.svg) · [PlantUML](docs/diagrams/b-success.puml) | [SVG](docs/diagrams/b-failover.svg) · [PlantUML](docs/diagrams/b-failover.puml) |

Для повторной отрисовки исходников нужен PlantUML с поддержкой ELK (проверено на 1.2026.2): `java -jar plantuml.jar -charset UTF-8 -tsvg docs/diagrams/*.puml`. Для чтения готовых SVG Java не нужна.

## Проверка критериев

| Балл / пункт | Где раскрыт |
|---|---|
| 1. Не менее 5 функциональных требований | requirements.md: FR-01–FR-10 |
| 2. Не менее 5 измеримых НФТ | requirements.md: NFR-01–NFR-10 |
| 3. Не менее 3 ASR и приоритеты | requirements.md: ASR-01–ASR-06 |
| 4. Не менее 3 архитектурных вопросов | requirements.md: Q-01–Q-05 |
| 5. Последствия каждого ASR | requirements.md: таблица ASR; RFC §8 |
| 6. Не менее 2 неподходящих решений | requirements.md: R-01–R-03 |
| 7. Не менее 2 неопределённостей | requirements.md: U-01–U-06 |
| 8. RFC с двумя решениями | RFC-001.md §6–9; шесть диаграмм |
| Расчёты, trade-offs, границы решения | RFC-001.md §3–4, §9–10 |

Численные показатели — проектные цели и допущения, а не результаты нагрузочного тестирования. Гарантия доставки ограничена доступностью хотя бы одного канала; подтверждение приёма провайдером и прочтение человеком разделены. Строгая внешняя exactly-once доставка при переключении каналов не заявляется.
