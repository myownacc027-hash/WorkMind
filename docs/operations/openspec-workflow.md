# OpenSpec в WorkMind

Используется стандартная схема `spec-driven` без собственной реализации CLI.
Версия CLI закреплена в [openspec/cli-version.txt](../../openspec/cli-version.txt);
официальный проект: https://github.com/Fission-AI/OpenSpec.

## Что где хранится

- `openspec/specs/` — действующие согласованные контракты продукта и правила разработки.
- `openspec/changes/<change>/` — будущие изменения: proposal, дельты specs, design, tasks.
- `openspec/changes/archive/` — завершённые и принятые изменения.
- `openspec/config.yaml` — общий контекст и правила подготовки артефактов.
- `AGENTS.md` — обязательные ограничения работы агента и сохранности живых данных.
- `docs/architecture.md`, ADR и runbooks — технические детали и эксплуатационные процедуры.
- `skills/workmind-retrieval/` — каноническая инструкция использования MCP.

Первоначальные спецификации описывают проверенные контракты из существующего
кода и ранее закреплённые правила. Это не исчерпывающая инвентаризация всех
возможностей и не подтверждение состояния конкретного экземпляра WorkMind.
Будущие функции не записывать в основные specs как реализованные.

## Рабочий процесс

1. Определить намерение и существующие требования; проверить, не открыт ли
   change по той же задаче.
2. Создать change: `openspec new change <name>`. Подготовить proposal,
   дельты spec, design и tasks по стандартной схеме.
3. Проверить все затрагиваемые сценарии и совместимость. Согласовать с
   владельцем существенные требования, риски, критерии приёмки и границы.
4. Реализовать только согласованный change; тестировать в изолированной среде.
   Если меняется агентский контракт, пересмотреть весь Skill и обновить его
   lock после проверки. Не изменять рабочий экземпляр incidental development.
5. Выполнить целевые/регрессионные тесты, проверки Skill и
   `openspec validate --all --strict --no-interactive`.
6. Зафиксировать доказательства и открытые ограничения. Не отмечать
   неподтверждённые задачи выполненными и не смешивать CI с живой приёмкой.
7. После выполнения критериев приёмки архивировать change командой
   `openspec archive <name>`, проверив перенос дельт в основные specs.
   Затем повторно проверить `openspec validate --all --strict --no-interactive`
   и `openspec validate --archived --no-interactive`.

Существенные изменения поведения, публичного контракта, архитектуры,
безопасности, хранения и обработки данных требуют change. Для существенного
рефакторинга или tooling/docs без изменения поведения использовать
`skip_specs: true` в метаданных change с явным обоснованием. Исправление
опечатки или небольшая техническая правка, не меняющая контракт и риски,
не требует отдельного change. Если правка входит в существующий change,
не создавать конкурирующую спецификацию.

## CLI на машине разработки

OpenSpec — инструмент разработки, а не runtime-зависимость WorkMind.
Проверки CI не открывают PostgreSQL, Qdrant, CAS или Outlook. Для запуска CLI
на Windows использовать отдельный checkout/worktree разработки, не
обновлять работающие Python-модули в каталоге эксплуатации.

При наличии Node.js 22.20.0 или новее в PowerShell, из корня checkout разработки:

```powershell
$version = (Get-Content .\openspec\cli-version.txt -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') { throw "Invalid OpenSpec version" }
npm.cmd install -g "@fission-ai/openspec@$version"
if ($LASTEXITCODE -ne 0) { throw "OpenSpec install failed" }
openspec.cmd --version
openspec.cmd list
openspec.cmd list --specs
openspec.cmd validate --all --strict --no-interactive
if ($LASTEXITCODE -ne 0) { throw "OpenSpec validation failed" }
```

Проектные specs и config уже находятся в Git; повторный init для их
создания не требуется. Для официальных интеграций Codex на машине разработки
проверить локальные legacy OpenSpec prompt/skill файлы и существующие
AGENTS.md перед запуском: init может удалять устаревшие файлы интеграции.
При наличии таких файлов сначала согласовать их замену. В изолированном
checkout с установленной закреплённой версией можно выполнить
`openspec init --scope project --tools codex`, затем проверить git diff,
не перезаписывая WorkMind Retrieval и не публикуя локальные пользовательские
данные. Вызывать workflow по имени skill, например
`$openspec-propose` или `$openspec-apply-change` в Codex, либо обычным
запросом с явным указанием change и требований AGENTS.md.

## Контроль в CI

`WorkMind OpenSpec / openspec-validate` выполняет строгую валидацию
спецификаций, активных изменений и завершённости архивов через закреплённый CLI.
`WorkMind skill contract` независимо сверяет MCP-инструменты и отслеживаемые
файлы Skill. Структурная валидация не доказывает корректность реализации,
полноту требований или соблюдение процесса агентом. Required status checks
для целевой ветки настраиваются отдельно в GitHub; наличие workflow само
по себе не блокирует merge или прямой push.
