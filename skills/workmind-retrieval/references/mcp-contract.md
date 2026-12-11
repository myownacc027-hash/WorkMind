# WorkMind MCP: фактический контракт

Сверено с `myownacc027-hash/WorkMind`, commit `03e2d08f5cb5ba1fc3084e2fc50e120f0269b50f`: `apps/mcp_server/server.py`, `apps/mcp_server/services.py`, `apps/mcp_server/audit.py`, `packages/search/hybrid.py`, `docs/architecture.md`. Это версия карты API, не утверждение о версии каждого установленного экземпляра. Уточнять параметры по live tool schema. В репозитории актуальность карты контролируется `skills/workmind-retrieval.contract.json` и `scripts/check_workmind_skill.py`; ссылка на исходный коммит обозначает первоначальную сверку, а не последний пересмотр. Имена в таблицах без транспортного префикса; DSH обычно добавляет `mcp__workmind__`.

## 1. Основные инструменты (23 чтение, 5 изменение/валидация)

### 16 инструментов первичных источников, аналитики и состояния

| Инструмент | Вход | Назначение |
|---|---|---|
| `search_workmind` | `query`, `limit=10`, `mode="hybrid"`, `source_type="all"`, `min_score=0.0`, `sender=null`, `filename=null`, `date_from=null`, `date_to=null`, `snippets_per_source=3` | Основной hybrid/semantic/lexical поиск; 1–50 сгруппированных источников, 1–10 фрагментов/источник |
| `count_workmind_emails` | `filters=null` | Точный счёт уникальных архивных писем; метаданные, без Qdrant |
| `list_workmind_emails` | `filters=null`, `page_size=50`, `cursor=null` | Ограниченный список с полной карточкой письма и продолжением |
| `aggregate_workmind_emails` | `group_by`, `filters=null`, `group_limit=100` | Точные агрегаты и отдельный total_count |
| `get_workmind_context_bundle` | `source_ref_or_id`, `source_type=null`, `include_thread=true`, `max_body_chars=6000`, `max_attachment_text_chars=12000`, `max_body_chars_per_thread_message=2000`, `max_thread_messages=8`, `query=null`, `evidence_limit=5` | Компактный исходный контекст, provenance и evidence_candidates; передавать исходный query, иначе evidence_candidates пуст |
| `search_emails` | `query`, `limit=10`, `min_score=0.0`, `sender=null`, `date_from=null`, `date_to=null` | Узкий семантический поиск писем; legacy |
| `search_exact` | `query`, `limit=20`, `sender=null`, `date_from=null`, `date_to=null`, `subject_only=false` | Буквальная подстрока в письмах; поиск по теме, телу, отправителю, получателям, Internet Message ID; максимум 100; сортировка по дате |
| `search_attachments` | `query`, `limit=10`, `min_score=0.0`, `filename=null`, `sender=null`, `date_from=null`, `date_to=null` | Узкий семантический поиск извлечённого текста вложений; legacy |
| `search_attachments_exact` | `query`, `limit=20`, `filename=null` | Буквальная подстрока в chunks вложений; максимум 100; НЕ принимает sender/date_from/date_to; результат ограничен pool и группировкой |
| `get_email_by_id` | `source_id`, `max_body_chars=50000`, `include_html=false` | Письмо, его отправитель, получатели, body, вложения, места хранения; ограничение по тексту |
| `get_email_thread` | `source_id`, `max_body_chars_per_message=20000` | Вся цепочка по UUID любого письма из неё; не принимает thread_id; может быть большой |
| `get_attachment_list` | `source_id` | Метаданные всех вложений письма; на вход UUID письма; не извлечённый текст |
| `get_attachment_by_id` | `source_id`, `max_text_chars=100000` | UUID конкретного вложения, текст, метаданные, `parent_source_id` и `parent_source_ref` |
| `get_document_by_id` | `source_id`, `max_text_chars=100000` | UUID отдельно импортированного документа и извлечённый текст |
| `get_workmind_status` | без параметров | Инвентарь PostgreSQL, состояние Qdrant, FTS, embedding_service, очередей/импорта |
| `get_workmind_extraction_status` | без параметров | Статус очереди structured knowledge, без аренды задач |

### 7 инструментов чтения производных знаний

| Инструмент | Вход | Назначение |
|---|---|---|
| `search_workmind_entities` | `query`, `entity_type=null`, `limit=20` | Найти сущность по canonical name, external ID, key |
| `get_workmind_entity` | `entity_ref_or_id`, `entity_type=null`, `include_claims=true`, `include_relations=true`, `include_timeline=true`, `include_evidence=true`, `include_excerpt=false` | Карточка сущности с claims, отношениями, событиями и evidence |
| `get_workmind_claims` | `entity_ref_or_id`, `entity_type=null`, `predicate=null`, `evidence_type=null`, `status=null`, `include_conflicts=true`, `include_relations=false`, `include_evidence=true`, `include_excerpt=false`, `limit=200` | Утверждения и конфликты; не отношения по умолчанию |
| `get_workmind_relations` | `entity_ref_or_id`, `entity_type=null`, `direction="both"`, `relation_type=null`, `status=null`, `include_evidence=true`, `include_excerpt=false`, `limit=200` | Входящие и исходящие связи; `direction=outgoing/incoming/both` |
| `get_workmind_timeline` | `entity_ref_or_id`, `entity_type=null`, `date_from=null`, `date_to=null`, `include_evidence=true`, `include_excerpt=false`, `limit=500` | Реальные events отдельно от dated_claims |
| `get_workmind_status_history` | `entity_ref_or_id`, `entity_type=null`, `predicate="current_status"`, `as_of=null`, `include_evidence=true`, `include_excerpt=false`, `limit=200` | История значения, актуальность на дату, конфликты |
| `get_workmind_knowledge_status` | без параметров | Объём и состояние structured knowledge, конфликты |

Использовать `from_entity_ref` / `to_entity_ref` непосредственно. Не запускать повторный поиск имени, когда ссылка на сущность уже есть. `entity_ref` не `source_ref`. Обычные claims и relations раздельны. `occurred_at` — утверждаемое время события; `observed_at`/`valid_from` у dated_claims не являются временем события. Интервалы `[valid_from, valid_to)`. Суперсессия не означает физическое удаление исторического утверждения. Проверять первичную evidence для фактических выводов.

## 2. Аналитика архива: единый объект filters

Все три инструмента принимают один типизированный объект, неизвестные поля
и некорректные значения отклоняются. Отсутствие filters означает все ящики
архива без ограничений (если их не более 100). Объект не принимает SQL.

| Поле filters | По умолчанию | Значение |
|---|---|---|
| mailbox | null | Точное имя архивного ящика (без учёта регистра) или UUID; неоднозначный/неизвестный ящик — ошибка |
| mailbox_address | null | Явно подтверждённый SMTP-адрес выбранного единственного ящика; иначе используется только настроенная идентичность |
| date_field | archive_date | archive_date = received_at или sent_at; либо sent_at, received_at без fallback |
| date_from | null | Включительная граница |
| date_to | null | Исключительная граница, даже для даты без времени |
| timezone | UTC | Именованная зона PostgreSQL; локальные даты и временные группы |
| sender | null | Буквальная подстрока имени/email отправителя, без учёта регистра |
| recipient | null | Буквальная подстрока имени/email любого получателя |
| folder | null | Буквальная подстрока записанного пути любого расположения; canonical path только если нет locations |
| subject | null | Буквальная подстрока темы |
| direction | all | all, incoming, outgoing, unknown, conflicting |
| has_attachments | null | true/false по архивному флагу, не по успеху индексации |

Условия объединяются AND. Даты YYYY-MM-DD означают локальные полуночи в
timezone; datetime требует явного смещения, всегда `[date_from,date_to)`.
Это отличается от date_to в старом search_workmind для даты без времени.
Пример суток MSK: `{"date_field":"received_at","date_from":"2022-02-24","date_to":"2022-02-25","timezone":"Europe/Moscow"}`.

Направление вычисляется относительно настроенного OUTLOOK_ACCOUNT_SMTP
только при единственном совпадающем логическом Mailbox.name, либо адреса
mailbox_address, явно подтверждённого владельцем. Проверять
mailboxes[].direction_identity_basis и direction_address в ответе.
incoming: иной SMTP-отправитель и собственный адрес среди получателей;
outgoing: свой SMTP-отправитель, иной SMTP-получатель и нет своего адреса
среди получателей; conflicting: свой адрес и отправитель, и получатель
(включая self/CC); остальное unknown. Названия/ID папок не являются
подтверждёнными ролями, aliases/рассылки/делегирование автоматически не
разрешаются. Это точные категории по имеющимся метаданным, не гарантия
истинного направления доставки Outlook. При direction-фильтре count и
aggregate возвращают direction_counts_before_filter после остальных условий.

Ответ count: count_semantics=total_unique_matching_messages, count —
уникальные EmailMessage.id в выбранном архиве; несколько расположений
или получателей не увеличивают его. Одинаковый Internet Message ID в разных
архивных строках не является автоматически одной строкой. Scope включает
filters, mailboxes, UTC-границы, timezone, snapshot_at и archive_only;
live_outlook_coverage_verified=false. Не обещать полноту живой почты.

Ответ list: page_size 1–100 (default 50), count_semantics=returned_page_size,
results, has_more, next_cursor. Сортировка selected_time DESC NULLS LAST,
source_id DESC. Передавать неизменные filters; cursor непрозрачный,
подписанный ключом текущего процесса. После перезапуска или смены области
начать заново. cross_page_snapshot=false: каждый вызов — свой снимок.
Карточка содержит sent_at, received_at, date, sender_name/email, subject,
source_ref, direction, canonical folder_path и folder_paths (до 20 путей),
folder_paths_total/truncated/basis. folder_paths_scope=matching при
folder-фильтре, иначе all_recorded. Не выдавать canonical path за все места.
Нет тела/фрагментов; для содержания открыть конкретное письмо.

Ответ aggregate: group_by = hour, day, week, month, hour_of_day, mailbox,
sender, recipient, folder, subject, direction, has_attachments. group_limit
1–200 (default 100). total_count — точный общий счёт, groups[].count —
точные количества уникальных писем в группах; groups_total, groups_returned,
groups_truncated и group_counts_additive определяют полноту и аддитивность.
Календарные hour/day/week/month имеют UTC value и local_start с фактическим
смещением, week начинается в понедельник. hour_of_day — 0–23. null — неизвестное
значение. Sender/recipient: email:нормализованный адрес либо name:нормализованное
имя (это не разрешённая идентичность человека). Mailbox value — UUID из scope.
Folder/recipient группы могут пересекаться; при соответствующем фильтре
группировать только совпавшие пути/получателей. Не суммировать их как общий count.
При усечении возвращённые группы точны, но не полный список групп.

Каждый аналитический вызов использует отдельный REPEATABLE READ READ ONLY
снимок, statement timeout 15 секунд и lock timeout 2 секунды, предел
ответа 512 КиБ. При ошибке или превышении лимита сузить фильтры или страницу,
не выполнять произвольный SQL. Штатный audit может записывать журнал вызова.
Все инструменты чтения не меняют первичные данные.

## 3. Ограничения поискового API

- `source_type`: `all`, `email`, `attachment`, `document`. `mode`: `hybrid`, `semantic`, `lexical`. Для идентификаторов `_channel_plan` может отключить embeddings независимо от выбранного режима. `min_score` — cosine threshold семантического канала; не применять высокий порог без причины.
- `sender` — подстрока в имени или email отправителя; у вложения относится к родительскому письму; исключает самостоятельные документы. Не является фильтром получателя. `filename` — подстрока имени attachment/document; исключает письма. Не передавать эти фильтры, когда тип неизвестен и они не обязательны.
- `date_from` включительно, `date_to` в виде `YYYY-MM-DD` включает весь указанный день UTC (сервер добавляет сутки и сравнивает `<`). ISO datetime `date_to` — исключительная граница, даже если описание инструмента называет её inclusive. Дата без зоны интерпретируется как UTC. Для отчёта по местным суткам передавать две ISO-границы с явным смещением и исключительным концом. Дата письма/вложения — `coalesce(received_at,sent_at)` родительского письма; документа — `source_date`. Отсутствие даты при активном фильтре может исключить источник. Не путать дату пересылки/архивирования с датой события или датой внутри файла.
- Поиск сначала разрешает metadata filters в source IDs, затем собирает lexical/semantic кандидаты и группирует chunks по `(source_type, UUID)`. Candidate limit зависит от запроса и настроек: `min(max(configured_limit, limit * 30), 2000)`. После ranking и quality gate подавляет дубли цепочки, content_hash, подписи excerpt. Не гарантирует исчерпывающую выборку и не возвращает offset/page cursor. `limit=50` не эквивалентен полному экспорту; слишком большой limit расширяет pool и нагрузку.
- `results[]`: `source_type`, `source_id`, `source_ref`, `parent_source_id`, `parent_source_ref`, `thread_id`, `subject`, `filename`, `sender_name`, `sender_email`, `date`, `folder_path`, `content_hash`, `rank`, `score`, `score_components`, `match_reasons`, `matched_chunks[]`. Последние содержат `chunk_id`, `chunk_index`, `matched_text`, оценки и признаки совпадений. Проверять реальные поля: часть может отсутствовать/быть null.
- `candidate_counts.semantic_chunks`, `lexical_chunks`, `unique_sources_before_filters`, `unique_sources_after_metadata_filters`, `unique_sources_after_quality_gate`, `collapsed_thread_or_file_duplicates`; `quality_rejections`, `warnings`, `elapsed_ms`. `count` — размер ответа. Если `warnings` есть, поиск мог выполниться только одним каналом. Ошибка (`ok:false`, `error`, `error_type`) не равна отсутствию совпадений. Отсутствие поля `ok` в обычном поисковом результате допустимо.
- `search_exact` и `search_attachments_exact` ограничены top results и literal substring; могут быть дороже на больших таблицах. В legacy exact attachments поле `chunk_index` присутствует, но `chunk_id` не возвращается. Для evidence открыть соответствующий `source_ref` через bundle с query. Не строить UUID по chunk_index.

## 4. Контекст и provenance

`source_ref` имеет форму `workmind://email/<UUID>`, `workmind://attachment/<UUID>` или `workmind://document/<UUID>`. Bundle принимает полный ref, либо UUID с `source_type`; предпочтительнее ref. `get_*_by_id` и `get_email_thread` принимают UUID без `workmind://...`. Из `get_attachment_list` брать `attachment_id` для открытия конкретного файла. Поля `parent_source_id/ref` у вложения ведут к письму, а не к другому вложению.

Для обязательной карточки письма использовать фактические `sender_name`, `sender_email`, `subject`, `source_ref`. В `get_email_by_id` и компактной карточке email в bundle доступны `sent_at` и `received_at`; поле `date` в выдаче и метаданных — `received_at` либо `sent_at` (для вложения — родительского письма). В `get_email_thread` каждая запись сообщения имеет собственные метаданные; не переносить дату и автора выбранного письма на всю цепочку. Не считать `date` временем отправки, если это не подтверждено. Если получена только неполная карточка, дочитать именно это письмо по UUID, а не подставлять поля соседнего источника. Часовой пояс и отсутствующие поля оформлять по SKILL.md.

Bundle (контракт v2) — компактная проекция, не полный экспорт. Жёсткие потолки: тело исходного письма 6000 символов, текст вложения/документа 12000, 8 сообщений цепочки, 2000 символов на сообщение, до 20 метаданных вложений/получателей в соответствующих блоках. `evidence_limit` ограничивается 1–20; передача query обязательна, чтобы сформировать `evidence_candidates`. Они содержат `source_ref`, `chunk_id`, `chunk_index`, `excerpt`, `excerpt_truncated`, `source_kind`, `score`, признаки совпадения. `source_kind` не является автоматически проверенной классификацией высказывания. Для длинного исходника читать необходимые документы/письма отдельными инструментами и проверять `body_truncated`, `text_truncated`, другие признаки отсечения. `get_attachment_by_id` и `get_document_by_id` читают извлечённый текст (при отсутствии файла — chunks); не обещают полный оригинал PDF/XLSX или исходную вёрстку.

## 5. Статус и эксплуатация

`get_workmind_status` возвращает `database`, `processing_jobs`, `chunk_statuses`, `attachment_statuses`, `document_statuses`, `hybrid_search`, `qdrant`, `embedding_service`, состояния синхронизации, импорта и configuration. Сравнить `database.chunks` с реальной областью вопроса; `chunk_statuses.indexed` с `qdrant.points_count` при ожидании полного соответствия. Проверить `hybrid_search.fts_index_ready`. `embedding_service` может быть недоступен даже при готовом Qdrant: это отдельный компонент. Не запускать его или импорт по собственной инициативе. Если `qdrant.status != green`, есть расхождения или warnings, ограничить выводы и сообщить о деградации. Статус индекса не подтверждает полноту исходного архива или бизнес-релевантность. Состояние `last_mail_sync` — архив на дату последнего обновления, не живой Outlook.

## 6. Инструменты с изменениями (запрещены при обычном поиске)

| Инструмент | Вход | Побочный эффект |
|---|---|---|
| `extract_workmind_knowledge` | `bundle_json` (строка JSON), `apply=false` | Валидация; `apply=true` сохраняет derived knowledge |
| `get_workmind_extraction_batch` | `limit=3`, `lease_minutes=null` | Арендует задания, меняет их состояние; не просто чтение |
| `validate_workmind_extraction_job` | `job_id`, `lease_token`, `bundle_json` | Валидирует и переводит задание в validated, освобождает lease |
| `apply_workmind_extraction_job` | `job_id` | Сохраняет previously validated bundle |
| `release_workmind_extraction_job` | `job_id`, `lease_token`, `reason="released by agent"`, `retry=true` | Освобождает аренду, возвращает pending/пропускает задание |

Только при явном запросе владельца на изменение производного знания: проверить актуальную canonical schema и identities, использовать существующие `source_ref` + `chunk_id` каждого claim/relation/event. Не выдумывать bundle schema. Сначала validate с `apply=false`, показать результат и точный план записи, затем отдельное согласие на `apply=true`. Для очереди не арендовать задачи без явного задания на обработку, использовать только выданный packet/evidence/token, соблюдать lease, не повторять неясную мутацию. Сохранять claim_id/claim_key для обновлений, не создавать дубли и не присваивать вымышленные даты. Секреты и lease_token не включать в пользовательский отчёт. Любые неизвестные схемы — остановить запись, не угадывать.

Аудит `audited_tool` фиксирует санитизированные сведения о вызове в PostgreSQL `AgentActionLog` (даже при чтении). Не считать skill гарантией отсутствия физических записей. Штатный audit не требует отдельного действия агента; не очищать его. Контроль разрешений на запись должен обеспечивать клиент/сервер, не только инструкция модели.
