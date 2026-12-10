# Соответствие Metagraph Central Storage API

[OpenAPI 3.1.0, версия API 1.0.0](../task/Metagraph_Storage_OpenAPI.yaml) — источник методов, маршрутов и схем. Независимый HTTP-стаб в SDK-01 проверяет все 16 операций, включая метод, путь, параметры, JSON и статус. Тесты сверяют обязательные и необязательные поля и вложенные схемы с машинной проекцией OpenAPI. Интеграционные тесты через Mock-сервер отдельно проверяют поведение хранилища. [Контрактный набор](../tests/test_contract.py)

## Матрица операций

| HTTP | OpenAPI | Метод SDK | Статусы YAML | Ответ | Сценарии через мок |
| --- | --- | --- | --- | --- | --- |
| GET `/health` | [getHealth](../task/Metagraph_Storage_OpenAPI.yaml#L46) | [get_health](../metagraph_sdk/client.py#L261) | 200 | `HealthResponse` | Статус Healthy |
| GET `/api/v1/revisions/head` | [getHeadRevision](../task/Metagraph_Storage_OpenAPI.yaml#L59) | [get_head_revision](../metagraph_sdk/client.py#L264) | 200 | `RevisionInfo` | Начальная ревизия, продвижение и откат |
| POST `/api/v1/elements` | [createElement](../task/Metagraph_Storage_OpenAPI.yaml#L72) | [create_element](../metagraph_sdk/client.py#L267) | 201 | `ElementMutationResponse` | Тип, атрибуты, дети и ID |
| GET `/api/v1/elements/{id}` | [getElementById](../task/Metagraph_Storage_OpenAPI.yaml#L94) | [get_element](../metagraph_sdk/client.py#L287) | 200, 404 | `MetagraphElementDto` | Кодирование `#`, чтение снимка, флаги, 404 |
| PATCH `/api/v1/elements/{id}` | [updateElement](../task/Metagraph_Storage_OpenAPI.yaml#L124) | [update_element](../metagraph_sdk/client.py#L301) | 200 | `ElementMutationResponse` | Изменение атрибута Atom. Изменение определения интернированного Pair отклоняется |
| GET `/api/v1/elements/{id}/subgraph` | [getSubgraph](../task/Metagraph_Storage_OpenAPI.yaml#L147) | [get_subgraph](../metagraph_sdk/client.py#L325) | 200 | `SubgraphDto` | Обход вложенности до одного уровня |
| POST `/api/v1/multidimensional/keys/intern` | [internMultidimensionalKey](../task/Metagraph_Storage_OpenAPI.yaml#L183) | [intern_key](../metagraph_sdk/client.py#L345) | 200 | `InternKeyResponse` | Стабильный ID при перестановке пар, привязка GEP |
| POST `/api/v1/multidimensional/slice` | [queryMultidimensionalSlice](../task/Metagraph_Storage_OpenAPI.yaml#L206) | [query_slice](../metagraph_sdk/client.py#L353) | 200 | `MultidimensionalSliceResponse` | Фильтры по паре и привязанному GEP |
| POST `/api/v1/links` | [mutateLink](../task/Metagraph_Storage_OpenAPI.yaml#L228) | [mutate_link](../metagraph_sdk/client.py#L369) | 200 | `ElementMutationResponse` | Активация связи и её чтение |
| POST `/api/v1/query/structured` | [executeStructuredQuery](../task/Metagraph_Storage_OpenAPI.yaml#L247) | [execute_structured_query](../metagraph_sdk/client.py#L391) | 200 | `StructuredQueryResponse` | Фильтр равенства, подсчёт и корректный JSON при ошибке числового расчёта |
| GET `/api/v1/history/elements/{id}` | [getElementHistory](../task/Metagraph_Storage_OpenAPI.yaml#L272) | [get_element_history](../metagraph_sdk/client.py#L422) | 200 | `HistoryResponse` | История изменения атрибута по интервалу ревизий |
| POST `/api/v1/memory/items` | [putMemoryItem](../task/Metagraph_Storage_OpenAPI.yaml#L297) | [put_memory](../metagraph_sdk/client.py#L435) | 200 | `MemoryItemDto` → `MemoryItem` | Три типа записи и обновление по ключу |
| POST `/api/v1/memory/search` | [searchMemoryItems](../task/Metagraph_Storage_OpenAPI.yaml#L319) | [search_memory](../metagraph_sdk/client.py#L461) | 200 | `MemoryItemDto[]` → `list[MemoryItem]` | Поиск по координатам, тегам, тексту и снимку |
| POST `/api/v1/proposals` | [createProposal](../task/Metagraph_Storage_OpenAPI.yaml#L340) | [create_proposal](../metagraph_sdk/client.py#L483) | 201 | `ProposalDto` | Pending без изменения графа |
| POST `/api/v1/proposals/{proposalId}/decision` | [decideProposal](../task/Metagraph_Storage_OpenAPI.yaml#L362) | [decide_proposal](../metagraph_sdk/client.py#L503) | 200, 409 | `ProposalDto` | Одобрение, отказ, устаревшая ревизия, атомарный откат |
| GET `/api/v1/events/stream` | [getEventsSinceRevision](../task/Metagraph_Storage_OpenAPI.yaml#L392) | [get_events](../metagraph_sdk/client.py#L512) | 200 | `StorageEventDto[]` | JSON-пакет, фильтр типов и включение событий с заданной ревизии |

Клиент проверяет схемы успешных ответов всех **16 операций**, включая вложенные поля, перечисления и диапазон `uint64`. Для 14 операций он возвращает JSON-структуры с сохранением дополнительных полей. Обе операции памяти декодируют известные значения `memoryKind` в `MemoryKind` и возвращают неизвестные строки как есть. В запросах допустимы только три значения из перечисления OpenAPI. [Схемы памяти](../task/Metagraph_Storage_OpenAPI.yaml#L851) · [Модели](../metagraph_sdk/models.py)

SDK отображает 404 и 409 на `NotFoundError` и `ConflictError`; прочие ошибки HTTP на `APIError`. Сетевые ошибки становятся `TransportError`. Неподходящий успешный статус, некорректный JSON (включая `NaN` и `Infinity`) и нарушение схемы ответа приводят к `ProtocolError`. Часть ошибок подготовки запроса остаётся стандартными исключениями Python. Мок отправляет `{"message": "…"}` для своих ошибок. YAML явно описывает 404 для чтения элемента и 409 для решения по предложению и не задаёт общую схему ошибок. [SDK](../metagraph_sdk/client.py#L189) · [Мок](../metagraph_sdk/mock/server.py)

## Расхождения в материалах

| Тема | Наблюдение | Рабочая трактовка SDK-00 |
| --- | --- | --- |
| Решение по предложению | Описание создания в YAML ссылается на `/approve`. Таблица путей YAML и все три справочных материала API показывают `/decision`. | Использовать `/decision`. [Операции YAML](../task/Metagraph_Storage_OpenAPI.yaml#L340) |
| Формат событий | Заголовок YAML упоминает SSE и опрос, но описана только выдача `application/json`. Full Specification, с. 4, описывает пакет. | Тестировать JSON-опрос. Уточнить, потребуется ли SSE. [События в YAML](../task/Metagraph_Storage_OpenAPI.yaml#L392) · [Full Specification](../task/Metagraph_API_Full_Specification_Document.pdf) |
| Тип GepId | Вводный текст YAML и Detailed Reference, с. 1, допускают JSON-число или строку. Схемы полей вроде `MetagraphElementDto.id` задают строку. Для параметра пути описана также десятичная строка. | Для полей DTO использовать строковый тип схемы. Согласовать представление и эквивалентность форм идентификатора. [GepIdPath и DTO](../task/Metagraph_Storage_OpenAPI.yaml#L422) · [Detailed Reference](../task/Metagraph_API_Complete_Detailed_Reference.pdf) |
| Типизированные факты | Full Specification, с. 6, указывает `structuredFact` как `object (TypedLiteralDto)`. В YAML это словарь именованных `TypedLiteralDto`. Схема ответа памяти поля не содержит. | Отправлять словарь. Для чтения в эксперименте определить согласованный путь через Graph API либо уточнить контракт. [Схемы памяти](../task/Metagraph_Storage_OpenAPI.yaml#L865) · [Full Specification](../task/Metagraph_API_Full_Specification_Document.pdf) |
| Конфликт ревизий | Detailed Reference, с. 3, описывает любое расхождение базы с текущей ревизией как 409. Текст `/decision` в YAML говорит об устаревшей базе при возникновении конфликта. | Документировать строгое сравнение как правило мока. Уточнить, допустима ли запись с устаревшей базой при непересекающихся изменениях. [YAML](../task/Metagraph_Storage_OpenAPI.yaml#L362) · [Detailed Reference](../task/Metagraph_API_Complete_Detailed_Reference.pdf) |

## Открытые вопросы контракта

- Уточнить связь `TypedLiteralDto.value` с заявленным типом и обязательность `field` для `sum`, `avg`, `min` и `max`. Схема агрегата требует только `function` и `alias`, а мок требует поле у всех функций, кроме `count`. [Типизированный литерал](../task/Metagraph_Storage_OpenAPI.yaml#L469) · [Агрегаты](../task/Metagraph_Storage_OpenAPI.yaml#L742)
- Уточнить правила связывания GEP, неизменяемость Pair и Key, канонизацию повторяющихся пар и семантику сравнения литералов разных типов. [Введение YAML](../task/Metagraph_Storage_OpenAPI.yaml#L5) · [Интернирование](../task/Metagraph_Storage_OpenAPI.yaml#L183)
- Согласовать точный поиск при пропущенных координатах, приоритеты выдачи, диапазон `limit` и политику доступа к памяти. Определить модель аутентификации для боевого сервиса. [Схемы памяти](../task/Metagraph_Storage_OpenAPI.yaml#L851)
- Уточнить единый формат ошибок, политику повторных решений по предложениям и поведение запросов на неизвестную ревизию. [Решения по предложениям](../task/Metagraph_Storage_OpenAPI.yaml#L362) · [Параметр ревизии](../task/Metagraph_Storage_OpenAPI.yaml#L429)
- Согласовать курсор и порядок событий на одной ревизии. Для предложений схема перечисляет `ProposalCreated` и `ProposalCommitted`. Уточнить необходимость отдельных событий отказа и конфликта. [Схема события](../task/Metagraph_Storage_OpenAPI.yaml#L1011)

## SDK-05 · Прикладные расширения

Все 16 операций и YAML сохранены. [Контрактные проверки двух режимов](../tests/test_persistent_mock.py) дополняют независимый стаб. Векторы, отбор, проверка и граф ролей работают поверх putMemoryItem и searchMemoryItems. Именованные Working-записи несут контрольные точки, теги и текст Semantic — подтверждённое правило и происхождение. Метаданные описаны в [ADR-0006](decisions/0006-consolidation.md). Параметр credential_provider относится к транспорту. Mock не проверяет права и допускает прямое чтение неполной координаты.

С владельцем API нужно согласовать гарантии полноты и порядка страниц, условную запись по ревизии, идемпотентность, контроль аренды запуска, пределы размеров тегов и JSON, формат передачи credentials и доступ к историческим снимкам. До этого нельзя гарантировать исчерпывающий поиск или exactly-once между процессами.
