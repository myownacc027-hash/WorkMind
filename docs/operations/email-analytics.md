# Аналитические инструменты WorkMind

Контракт первой версии: [действующий проект изменения](../../openspec/changes/add-email-analytics/design.md).
Три добавочных MCP-инструмента используют PostgreSQL без Qdrant и embeddings.
Существующие 25 инструментов остаются совместимыми; новый набор — 28.
Миграций, новых индексов, изменения формата хранения и повторной индексации нет.

## Примеры

```json
{"filters":{"date_field":"received_at","date_from":"2022-02-24","date_to":"2022-02-25","timezone":"Europe/Moscow"}}
```

Передать этот объект как аргументы count_workmind_emails для точного числа
архивных писем с recorded received_at за местные сутки. Для входящих
добавить direction="incoming" и при необходимости mailbox. Считать только
категорию, подтверждённую настроенной или явно согласованной SMTP-идентичностью.
В отчёте показать unknown/conflicting и ограничения доставки. Папка Inbox
не доказывает направление; архив может не содержать все письма Outlook.

```json
{"group_by":"sender","filters":{"date_field":"received_at","date_from":"2022-02-24","date_to":"2022-02-25","timezone":"Europe/Moscow"},"group_limit":50}
```

Передать в aggregate_workmind_emails. total_count — уникальные письма;
groups_truncated не означает приблизительные counts. Группы folder/recipient
могут пересекаться. Временные группы имеют UTC-ключ и local_start.

```json
{"filters":{"subject":"example"},"page_size":25}
```

Передать в list_workmind_emails. Продолжить по next_cursor с теми же фильтрами.
В списке только метаданные, в том числе sent_at, received_at, sender, subject,
source_ref, folder_paths. Читать тело отдельно при необходимости.

Полный контракт и сценарии — [MCP catalog](../../skills/workmind-retrieval/references/mcp-contract.md)
и [Skill workflows](../../skills/workmind-retrieval/references/workflows.md).

## Проверки

`tests/test_email_analytics_postgres.py` использует специально выделенную
синтетическую PostgreSQL 17 (имя БД workmind_analytics_test, пользователь
analytics_test, loopback, отдельная случайная схема). Никогда не направлять
эти тесты на рабочую БД. GitHub Actions поднимает изолированный service
container. Тесты не используют реальные письма или Qdrant.
Обязательные проверки: SQL-планы, 120 тыс. синтетических сообщений, границы
дат и DST, повторные расположения/получатели, неизвестное направление,
keyset с одинаковыми timestamps/null, read-only snapshot, timeout,
совместимость MCP и аудит, OpenSpec и контракт Skill.

## Развёртывание

Разрабатывать и тестировать вне рабочего checkout. После отдельного
согласования обновить только утверждённые файлы новой версии в контролируемое
окно. Не менять файлы, используемые активными процессами. Перезапустить
MCP-клиента/процесс и обновить его копию канонического Skill из той же версии.
PostgreSQL, Qdrant, CAS, embedding-сервис и планировщики не требуют миграции
из-за этой функции. Проверить зарегистрированные 28 инструментов, exact count,
список и группировку на разрешённых локальных данных. Сравнить total_count
и count при одинаковых фильтрах; проверить unknown/conflicting и
границы архива. При необходимости вернуть предыдущие MCP-модули и Skill.
Не обещать готовность рабочей установки до фактической проверки.
