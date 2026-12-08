# Соответствие Metagraph Central Storage API

[OpenAPI 3.1.0, версия API 1.0.0](../task/Metagraph_Storage_OpenAPI.yaml) — источник методов, маршрутов и схем. Аудит на `328d1587b537511ca81dc68e2c0a5f7792d1ad50` сверил все `operationId` и одну отправку каждого метода SDK с заполненными полями и подменённым `urlopen`. Проверены метод, путь, сериализация параметров и полей, статус успеха и внешняя форма JSON. Интеграционный набор вызывает все 16 операций через локальный HTTP-мок. Полная проверка схем, граничных значений и совместимости с будущим хранилищем ещё предстоит.

## Матрица операций

| HTTP | OpenAPI | Метод SDK | Статусы YAML | Ответ | Что проверено через мок |
| --- | --- | --- | --- | --- | --- |
| GET `/health` | [getHealth](../task/Metagraph_Storage_OpenAPI.yaml#L46) | [get_health](../metagraph_sdk/client.py#L163) | 200 | `HealthResponse` | Статус Healthy |
| GET `/api/v1/revisions/head` | [getHeadRevision](../task/Metagraph_Storage_OpenAPI.yaml#L59) | [get_head_revision](../metagraph_sdk/client.py#L166) | 200 | `RevisionInfo` | Начальная ревизия, продвижение и откат |
| POST `/api/v1/elements` | [createElement](../task/Metagraph_Storage_OpenAPI.yaml#L72) | [create_element](../metagraph_sdk/client.py#L169) | 201 | `ElementMutationResponse` | Тип, атрибуты, дети и ID |
| GET `/api/v1/elements/{id}` | [getElementById](../task/Metagraph_Storage_OpenAPI.yaml#L94) | [get_element](../metagraph_sdk/client.py#L187) | 200, 404 | `MetagraphElementDto` | Кодирование `#`, чтение снимка, флаги, 404 |
| PATCH `/api/v1/elements/{id}` | [updateElement](../task/Metagraph_Storage_OpenAPI.yaml#L124) | [update_element](../metagraph_sdk/client.py#L199) | 200 | `ElementMutationResponse` | Изменение атрибута Atom. Мок также допускает изменение интернированного Pair с рассогласованием среза |
| GET `/api/v1/elements/{id}/subgraph` | [getSubgraph](../task/Metagraph_Storage_OpenAPI.yaml#L147) | [get_subgraph](../metagraph_sdk/client.py#L221) | 200 | `SubgraphDto` | Обход вложенности до одного уровня |
| POST `/api/v1/multidimensional/keys/intern` | [internMultidimensionalKey](../task/Metagraph_Storage_OpenAPI.yaml#L183) | [intern_key](../metagraph_sdk/client.py#L239) | 200 | `InternKeyResponse` | Стабильный ID при перестановке пар, привязка GEP |
| POST `/api/v1/multidimensional/slice` | [queryMultidimensionalSlice](../task/Metagraph_Storage_OpenAPI.yaml#L206) | [query_slice](../metagraph_sdk/client.py#L245) | 200 | `MultidimensionalSliceResponse` | Фильтры по паре и привязанному GEP |
| POST `/api/v1/links` | [mutateLink](../task/Metagraph_Storage_OpenAPI.yaml#L228) | [mutate_link](../metagraph_sdk/client.py#L259) | 200 | `ElementMutationResponse` | Активация связи и её чтение |
| POST `/api/v1/query/structured` | [executeStructuredQuery](../task/Metagraph_Storage_OpenAPI.yaml#L247) | [execute_structured_query](../metagraph_sdk/client.py#L281) | 200 | `StructuredQueryResponse` | Фильтр равенства, подсчёт. На ручной проверке переполнение суммы нарушило JSON |
| GET `/api/v1/history/elements/{id}` | [getElementHistory](../task/Metagraph_Storage_OpenAPI.yaml#L272) | [get_element_history](../metagraph_sdk/client.py#L310) | 200 | `HistoryResponse` | История изменения атрибута по интервалу ревизий |
| POST `/api/v1/memory/items` | [putMemoryItem](../task/Metagraph_Storage_OpenAPI.yaml#L297) | [put_memory](../metagraph_sdk/client.py#L321) | 200 | `MemoryItemDto` → `MemoryItem` | Три типа записи и обновление по ключу. SDK принимает только известные значения типа в ответе |
| POST `/api/v1/memory/search` | [searchMemoryItems](../task/Metagraph_Storage_OpenAPI.yaml#L319) | [search_memory](../metagraph_sdk/client.py#L346) | 200 | `MemoryItemDto[]` → `list[MemoryItem]` | Поиск по координатам, тегам, тексту и снимку. Действует то же ограничение декодера |
| POST `/api/v1/proposals` | [createProposal](../task/Metagraph_Storage_OpenAPI.yaml#L340) | [create_proposal](../metagraph_sdk/client.py#L368) | 201 | `ProposalDto` | Pending без изменения графа |
| POST `/api/v1/proposals/{proposalId}/decision` | [decideProposal](../task/Metagraph_Storage_OpenAPI.yaml#L362) | [decide_proposal](../metagraph_sdk/client.py#L386) | 200, 409 | `ProposalDto` | Одобрение, отказ, устаревшая ревизия, атомарный откат |
| GET `/api/v1/events/stream` | [getEventsSinceRevision](../task/Metagraph_Storage_OpenAPI.yaml#L392) | [get_events](../metagraph_sdk/client.py#L393) | 200 | `StorageEventDto[]` | JSON-пакет, фильтр типов и включение событий с заданной ревизии |

Маршруты и форма сообщений совпали для **16 из 16** операций. В 14 операциях клиент передаёт вложенные данные как JSON, проверяя форму верхнего уровня. Обе операции памяти отклоняют формально допустимую строку `FutureKind`, потому что `MemoryItemDto.memoryKind` описан как строка без перечисления, а SDK декодирует её через `MemoryKind`. `createdAtUtc` при этом проверяется только на тип строки. [Декодирование записи](../metagraph_sdk/models.py#L109)

SDK отображает 404 и 409 на `NotFoundError` и `ConflictError`; прочие ошибки HTTP на `APIError`. Сетевые ошибки становятся `TransportError`. Неподходящий успешный статус, ошибки декодирования JSON и неверная форма ответа приводят к `ProtocolError`. Часть ошибок подготовки запроса остаётся стандартными исключениями Python. Мок отправляет `{"message": "…"}` для своих ошибок. YAML явно описывает 404 для чтения элемента и 409 для решения по предложению и не задаёт общую схему ошибок. [SDK](../metagraph_sdk/client.py#L106) · [Мок](../metagraph_sdk/mock/server.py#L86)

## Расхождения в материалах

| Тема | Наблюдение | Рабочая трактовка SDK-00 |
| --- | --- | --- |
| Решение по предложению | Описание создания в YAML ссылается на `/approve`. Таблица путей YAML и все три справочных материала API показывают `/decision`. | Использовать `/decision`. [Операции YAML](../task/Metagraph_Storage_OpenAPI.yaml#L340) |
| Формат событий | Заголовок YAML упоминает SSE и опрос, но описана только выдача `application/json`. Full Specification, с. 4, описывает пакет. | Тестировать JSON-опрос. Уточнить, потребуется ли SSE. [События в YAML](../task/Metagraph_Storage_OpenAPI.yaml#L392) · [Full Specification](../task/Metagraph_API_Full_Specification_Document.pdf) |
| Тип GepId | Вводный текст YAML и Detailed Reference, с. 1, допускают JSON-число или строку. Схемы полей вроде `MetagraphElementDto.id` задают строку. Для параметра пути описана также десятичная строка. | Для полей DTO использовать строковый тип схемы. Согласовать представление и эквивалентность форм идентификатора. [GepIdPath и DTO](../task/Metagraph_Storage_OpenAPI.yaml#L422) · [Detailed Reference](../task/Metagraph_API_Complete_Detailed_Reference.pdf) |
| Типизированные факты | Full Specification, с. 6, указывает `structuredFact` как `object (TypedLiteralDto)`. В YAML это словарь именованных `TypedLiteralDto`. Схема ответа памяти поля не содержит. | Отправлять словарь. Для чтения в эксперименте определить согласованный путь через Graph API либо уточнить контракт. [Схемы памяти](../task/Metagraph_Storage_OpenAPI.yaml#L865) · [Full Specification](../task/Metagraph_API_Full_Specification_Document.pdf) |
| Конфликт ревизий | Detailed Reference, с. 3, описывает любое расхождение базы с текущей ревизией как 409. Текст `/decision` в YAML говорит об устаревшей базе при возникновении конфликта. | Документировать строгое сравнение как правило мока. Уточнить, допустима ли запись с устаревшей базой при непересекающихся изменениях. [YAML](../task/Metagraph_Storage_OpenAPI.yaml#L362) · [Detailed Reference](../task/Metagraph_API_Complete_Detailed_Reference.pdf) |

## Открытые вопросы контракта

- Утвердить открытый или перечислимый тип `MemoryItemDto.memoryKind` и политику совместимости новых значений. [Ответ памяти](../task/Metagraph_Storage_OpenAPI.yaml#L913)
- Уточнить валидацию `TypedLiteralDto.value`, диапазон `uint64` и обязательность `field` для `sum`, `avg`, `min` и `max`. Схема агрегата требует только `function` и `alias`, а мок требует поле у всех функций, кроме `count`. [Типизированный литерал](../task/Metagraph_Storage_OpenAPI.yaml#L469) · [Агрегаты](../task/Metagraph_Storage_OpenAPI.yaml#L742)
- Уточнить правила связывания GEP, неизменяемость Pair и Key, канонизацию повторяющихся пар и семантику сравнения литералов разных типов. [Введение YAML](../task/Metagraph_Storage_OpenAPI.yaml#L5) · [Интернирование](../task/Metagraph_Storage_OpenAPI.yaml#L183)
- Согласовать точный поиск при пропущенных координатах, приоритеты выдачи, диапазон `limit` и политику доступа к памяти. Определить модель аутентификации для боевого сервиса. [Схемы памяти](../task/Metagraph_Storage_OpenAPI.yaml#L851)
- Уточнить единый формат ошибок, политику повторных решений по предложениям и поведение запросов на неизвестную ревизию. [Решения по предложениям](../task/Metagraph_Storage_OpenAPI.yaml#L362) · [Параметр ревизии](../task/Metagraph_Storage_OpenAPI.yaml#L429)
- Согласовать курсор и порядок событий на одной ревизии. Для предложений схема перечисляет `ProposalCreated` и `ProposalCommitted`. Уточнить необходимость отдельных событий отказа и конфликта. [Схема события](../task/Metagraph_Storage_OpenAPI.yaml#L1011)
