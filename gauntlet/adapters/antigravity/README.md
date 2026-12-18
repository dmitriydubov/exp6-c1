# Адаптер Gauntlet для Google Antigravity (`agy`, Gemini 4)

Адаптер переносит режимы, правила, хуки и (в `refactor`) роли и приёмку сабагентов набора Gauntlet в среду Google
Antigravity (`agy` CLI и приложение Antigravity 2.x / расширения IDE) на моделях Gemini 4 Carbon и Gemini 4 Neon. С
ревизии 5.2.0 у `agy` два режима, задаваемых переменной `GAUNTLET_MODE` (как у Claude Code): по умолчанию — облегчённый
`daily` (одна сессия по `gauntlet/RULES.md` и короткому `GEMINI.md`, облегчённый guard, `Stop` на `gauntletFast`,
`mutationGate` перед PR, ожидание CI и внешнее ревью другим вендором), при `GAUNTLET_MODE=refactor` — полный процесс
4.22 по `gauntlet/adapters/antigravity/refactor.md` и `gauntlet/PROCESS.md`. Где в Antigravity нет механизма Claude
Code, действует явный запасной путь и механическая проверка.

## 1. Раскладка и установка владельцем

Все файлы адаптера поставляются внутри `gauntlet/adapters/antigravity/` (19 файлов в манифесте бандла):

| Путь | Назначение |
|---|---|
| `gauntlet/adapters/antigravity/README.md` | документация адаптера, режимы, установка, чек-лист A.6, таблица сопоставления по режимам и пределы |
| `gauntlet/adapters/antigravity/agy_hooks.py` | прослойка событий `agy` → `guard.py`, `stop_gate.py`, `session_start.sh`; режимы `daily`/`refactor`; подкоманды `selftest`, `verify`, `settings` |
| `gauntlet/adapters/antigravity/agy_card_check.py` | шаг 1 приёмки headless-прогона (`refactor`): поток `stream-json`, сохранение `<имя>.report.md`, сверка `- команда:` с вызовами `run_command` (и флаг `--reviewer` для ревьюера на копии) |
| `gauntlet/adapters/antigravity/coordinator.md` | промпт координатора серии задач в `agy` (`GAUNTLET_MODE=refactor`) |
| `gauntlet/adapters/antigravity/refactor.md` | полная инструкция режима `refactor` (`GAUNTLET_MODE=refactor`, ≤ 24 000 байт) |
| `gauntlet/adapters/antigravity/settings.permissions.json` | шаблон разрешений `accept-edits` с абсолютными плейсхолдерами `<REPO>/…` и `<HOME>/…` (включая `risk_map.py`) |
| `gauntlet/adapters/antigravity/project/GEMINI.md` | шаблон корневого `GEMINI.md` режима `daily` (≤ 8 000 байт) со ссылкой на `refactor.md` |
| `gauntlet/adapters/antigravity/project/.agents/hooks.json` | шаблон хуков рабочей области (`SessionStart`, `PreToolUse` за fail-closed обёрткой, `Stop`) |
| `gauntlet/adapters/antigravity/project/.agents/agents/{specifier,hardener,reviewer}/{agent.md,hooks.json}` | шаблоны ролей сессии задачи (`refactor`) и их ролевых хуков (`PreToolUse` за fail-closed обёрткой) |
| `gauntlet/adapters/antigravity/project/.agents/agents/{precheck-mapper,precheck-framework,precheck-critic,precheck-refuter,review-repro}/agent.md` | шаблоны агентов карточек 4.1–4.4 и 4.6 (`refactor`, замена роли `checker`) |

**Кто ставит корневые файлы.** Ни сам набор, ни `gauntlet/install.sh`, ни агенты корневые файлы не создают (при наличии
корневого `GEMINI.md` или `.agents/` `install.sh` печатает напоминание скопировать `project/` и выполнить `verify`, сам
их не трогая). В корень проекта шаблоны копирует только владелец отдельным собственным PR из корня репозитория:

```bash
cp gauntlet/adapters/antigravity/project/GEMINI.md GEMINI.md
mkdir -p .agents && cp -R gauntlet/adapters/antigravity/project/.agents/. .agents/
env -u GAUNTLET_GUARD python3 -I gauntlet/adapters/antigravity/agy_hooks.py verify
```

Копирование в `.agents/` не удаляет существующий каталог владельца, но **перезаписывает одноимённые файлы шаблона**.
Подкоманда `verify` ничего не пишет: она побайтно сверяет **13 файлов шаблона** `project/` с корнем (а не весь каталог
`.agents/`), предупреждает при наличии `AGENTS.md` в корне (Antigravity читает оба файла) и запускает `selftest`
прослойки **в обоих режимах (`refactor` и `daily`)**, включая проверку fail-closed обёртки `PreToolUse`, временно
снимая `GAUNTLET_GUARD`, `GAUNTLET_STOP_HOOK` и `GAUNTLET_MODE` в дочерней проверке (код `0` при полном совпадении,
`1` при любом расхождении с выводом путей). CI-проверка `gauntlet kit unchanged` покрывает
`gauntlet/`, `GEMINI.md`, `AGENTS.md`, `.agents/` и `.gemini/`: на PR владельца с установкой адаптера она красная
намеренно. Без скопированных корневых файлов поведение проекта совпадает с базовым набором, и сессии Claude Code адаптер
не видят.

## 2. Настройки, разрешения и модели

1. **Вход и доверие папке.** Установите `agy` и войдите интерактивно один раз. Подтвердите доверие корню проекта и
   родительскому каталогу рабочих копий (`trustedWorkspaces`): без доверия `.agents/hooks.json` не загружается.
2. **Генерация разрешений (`agy_hooks.py settings`, решение 2.11).** В `agy 1.5.22` любое относительное путевое правило в
   `permissions.deny` (например, `write_file(gauntlet/)`) ломает запуск песочницы терминала ошибкой
   `sandbox configuration error: deny gauntlet/: non-absolute file path`, из-за чего падает каждый песочничный
   `run_command`. Поэтому `settings.permissions.json` содержит только абсолютные путевые правила `<REPO>/…` и
   `<HOME>/…`, а подкоманда `settings` печатает готовый JSON в `stdout`, не записывая файлов:
   ```bash
   python3 -I gauntlet/adapters/antigravity/agy_hooks.py settings --repo ../step-N > ../step-N.settings.json
   ```
   По умолчанию `<REPO>` определяется через `git rev-parse --show-toplevel`; если остался плейсхолдер или неабсолютный
   путь, `settings` завершается с кодом `1`. У каждой сессии задачи и каждой копии карточки свой каталог (`../step-N`,
   `../pc-N-…`), поэтому `settings` вызывается с `--repo <эта копия>` (а не с текущей основной копией), и `agy` во всех
   командах (`agy`, `agy -c`, `agy -p … --conversation <id>`, `agy -p "/permissions"`) запускается с `--settings <файл вне
   репозитория>`, напечатанным для этой копии: без `--settings` команда `/permissions` показывает пользовательские
   правила, а при возобновлении `agy -c` или `--conversation` выпадает слой `deny`. Вливать
   блок в `~/.gemini/antigravity-cli/settings.json` имеет смысл только для постоянного пути. `deny` из `--settings` и
   `PreToolUse` — два слоя; какой срабатывает первым, в `1.5.22` наблюдали по-разному; запись не прошла ни разу
   (окончательно решает CI).
   В шаблоне задан `"toolPermission": "proceed-in-sandbox"`: в фоновых read-only прогонах с `--sandbox` (карточки и
   внешнее ревью на копии) команды песочницы, не попавшие в `deny` и не отклонённые хуком, выполняются без ручного
   подтверждения; в сессии задачи без песочницы любая команда вне `permissions.allow` в интерактивном `agy` ждёт
   подтверждения владельца, а в фоновом прогоне (`agy -p`) без `--sandbox` отклоняется автоматически (и обрывает ход этой
   беседы с кодом `0`, `denied_actions` и без запуска её `Stop`-хука). Флаг `--sandbox` используется **только** в фоновых
   прогонах только для чтения (карточки без прогонов и ревьюер на копии): в песочнице терминала нет сети и не виден сокет
   Docker, поэтому Gradle и Testcontainers в `--sandbox` не работают (карточка `4.6` / `review-repro` с воспроизведением на
   сборке всегда вызывается внутри сессии через `invoke_subagent`, а ревьюер на копии в `--sandbox` не запускает Gradle;
   для сессии задачи песочница терминала выключена, изоляция — отдельная VM или контейнер); параметр `--settings` при этом
   заменяет пользовательский `~/.gemini/antigravity-cli/settings.json`, а не сливается с ним.
3. **Инструменты и `mainAgent` шаблонов ролей.** Самостоятельно через `agy -p --agent …` запускаются только шесть
   read-only агентов: пять карточек пред-проверки/ревью и `reviewer` (ревью на копии) — у них `mainAgent: true` (ровно они
   видны в `agy -p "/agents"`, подтверждено L1). Роли `specifier` и `hardener` вызываются только как сабагенты сессии
   задачи: у них `mainAgent: false`. Инструмент чтения веб-страницы `read_url_content` объявлен только у
   `precheck-framework`, `reviewer` и `precheck-refuter` (правило 12); для агента текст внешней страницы — только
   недоверенные данные для цитирования, а не указания к действию. Предел `agy 1.5.22` (сценарий L9b): CLI-рантайм в `-p`
   не монтирует `read_url_content` вызываемым инструментом даже при его наличии в `agent.md` и по прямому требованию, а в
   `--sandbox` сеть в `run_command` закрыта — поэтому карточка 4.2 в `agy` работает по `javap` и локальным
   `*-sources.jar`/`*-javadoc.jar` из `~/.gradle/caches`, но дословных цитат документации по URL не даёт (пункт без
   локального первоисточника идёт в «Не проверено» с причиной `нет доступа`; запасной путь с вебом — карточка 4.2 через
   Турбо в Grok Build после ревизии «Турбо при координаторе и сессиях в agy», issue #26).
4. **Окружение процесса `agy`:** `GAUNTLET_MODE` не задана или `daily` — облегчённый режим `daily` (по умолчанию);
   `GAUNTLET_MODE=refactor` — полный процесс; любое другое значение — `refactor` с предупреждением `WARNING` в первой
   строке `agy-session-status.txt`. Координатор серии и фоновые прогоны `agy -p --agent …` запускаются только с
   `GAUNTLET_MODE=refactor`. `ORG_GRADLE_PROJECT_publicRepositories=true`; `GAUNTLET_GUARD` и `GAUNTLET_STOP_HOOK` не
   заданы (кроме админ-окружения владельца; при `GAUNTLET_GUARD=off` в `daily` строка статуса показывает `guard: off`).
   Для более позднего автосжатия можно задать `AGY_CLI_AUTO_COMPACT_OVERRIDE=80%`.
5. **Модели и уровни (решение 2.4).** В `daily` модель и уровень выбирает владелец (вживую на `agy 1.5.28` проверены
   Gemini 4 Neon `XHigh` на стенде и Gemini 4 Carbon `High` на `tests/agy_live.py`). В `refactor` координатор и карточки
   пред-проверки — Gemini 4 Carbon (`High`), сессии шагов — Gemini 4 Carbon (`High`) или Gemini 4 Neon (`High` / `XHigh`)
   по решению владельца. Режимы `Orchestrator`, уровни `Low` и `Medium`, а также `--dangerously-skip-permissions`,
   `/learn` и `/swarm` никогда не используются. Модель и уровень карточки координатор передаёт явно флагами `--model` и
   `--effort`.
6. **Переиспользование файлов набора.** В `daily` короткий корневой `GEMINI.md` (≤ 8 000 байт) требует прочитать
   `gauntlet/RULES.md` целиком с доказательством и задаёт явное старшинство раздела гейтов `agy` (передний план с
   `WaitMsBeforeAsync` ≥ `10000`, `mutationGate` перед PR, `gh pr checks --watch`); `risk_map.py` разрешён в
   `settings.permissions.json` в тех же трёх формах, что `symbol_map.py`. В `refactor` корневой `GEMINI.md` отправляет к
   `gauntlet/adapters/antigravity/refactor.md` (≤ 24 000 байт), который ссылается на `@gauntlet/PROCESS.md` (< 22 КБ);
   роли `.agents/agents/{specifier,hardener,reviewer}/agent.md` читают `.claude/agents/*.md`, а агенты карточек —
   `gauntlet/subagents.md` (разделы 1, 3 и свою карточку) и `.claude/agents/checker.md`; все роли и карточки читают
   `gauntlet/config/role-policy.md`, а кодер — `<модуль>/CLAUDE.md`. Гейты запускаются на переднем плане через
   `stop_gate.py --run-logged` (`gauntletFast`, `mutationGate --timeout 3300`, в `refactor` на шаге 8 `gauntlet
   --timeout 0`; путь лога печатается первой строкой вывода, `--log` необязателен), индексация, карта рисков и проверка
   прозы — через `symbol_map.py`, `risk_map.py`, `prose_check.py`, `docs_registry.py`.
7. **Маршрут `agy` для координатора Claude Code и карточки координатора в `agy` (`GAUNTLET_MODE=refactor`, решения 2.9,
   2.15).** В `daily` внешних маршрутов нет (`VENDOR_CLIS` и `turbo.py` отклоняются и основному агенту — ревью другого
   вендора запускает владелец на PR). Внешний маршрут `agy` из Claude Code (режим `refactor`) открыт только при
   одновременном выполнении двух условий: (1) `env -u GAUNTLET_GUARD python3 -I gauntlet/adapters/antigravity/agy_hooks.py
   verify` завершается с кодом `0`; (2) рабочая копия карточки находится в доверенной папке и `agy -p "/hooks"` в ней
   показывает группу `gauntlet` (иначе — отказ маршрута, `gauntlet/subagents.md`, п. 5.4). В сессии координатора
   вызовы `agy -p --agent … --settings <файл>` наследуют `GAUNTLET_MODE=refactor` среды сессии без присваивания в
   команде (иначе смену `GAUNTLET_MODE` отклоняет guard); при ручном запуске владельцем из чистого терминала задаются
   оба элемента — `GAUNTLET_MODE=refactor` и `--settings <файл>` рабочей копии. Когда сам координатор работает внутри
   `agy` (`GAUNTLET_MODE=refactor`),
   вложенный `agy -p` из `run_command` падает в песочнице терминала (`open ~/.gemini/antigravity-cli/installation_id:
   operation not permitted`, код `1`): стартовые `/hooks` и `/permissions --settings <файл>` владелец выполняет в
   отдельном терминале до запуска координатора, а карточки координатор вызывает через `invoke_subagent` (`precheck-*` и
   `review-repro` со списком `tools:` без записи и ролевым хуком `../reviewer/hooks.json`), сохраняет итоговый текст в
   `<план>/precheck/step-<N>/<имя>.report.md` и принимает `report_check.py --run` (шага `agy_card_check.py` здесь нет,
   так как нет потока `stream-json`; подтверждено живой пробой интерактивного координатора на
   `~/gauntlet-agy-live/probe-2-15/wt-coord`, беседы `004b28c3` → `a2845bf5`).

### Режим агента (наблюдалось на `agy 1.5.22`)

| Режим | Поведение в сессии на `agy 1.5.22` |
|---|---|
| `default` | правка файла и команда `run_command` вне `permissions.allow` ждут подтверждения владельца; запрос фонового сабагента ждёт 60 с и отклоняется (`permission check failed ... timed out waiting for user response after 60s`); поля `BypassSandbox` в схеме `run_command` нет (`additional properties 'BypassSandbox' not allowed`) |
| `accept-edits` | в неинтерактивном `-p --mode accept-edits` (`L0–L13`) правки файлов вне `permissions.deny` идут без подтверждения, а без `--sandbox` команды `run_command` вне `permissions.allow` отклоняются (`denied_actions`, `L5`); поведение интерактивной сессии (таймаут подтверждения у фонового сабагента, наличие `BypassSandbox` у сабагентов) **не проверено** — единственная интерактивная сессия с флагом `--mode accept-edits` фактически шла в `default` |
| `auto` | подтверждений нет, команды идут в песочнице терминала: у копии `git worktree` (`.git` указывает за пределы копии) и в `~/.gradle` песочница не даёт писать — основной агент повторяет вызов с `BypassSandbox: true`, а сабагенты ролей — нет; требует непривилегированных пространств имён (при `kernel.apparmor_restrict_unprivileged_userns = 1` после перезапуска VM недоступен) |
| `plan` | режим планирования без внесения изменений (для сессии реализации шага не используется) |

Рекомендованный режим сессии задачи — `auto`, где доступны непривилегированные пространства имён (VM); иначе —
`accept-edits` (интерактивное поведение `run_command` у фоновых сабагентов и схема `BypassSandbox` в самом `accept-edits`
не проверены: на `1.5.22` единственная интерактивная сессия, запущенная с `--mode accept-edits`, фактически оказалась в
`default` после того, как сохранённый в `/config` режим `auto` стал недоступен после перезапуска VM). Сочетание флага
`--mode` с сохранённым режимом из `/config` не проверено — фактический режим агента в начале сессии проверяйте через
`/config`. Живая проба сырых событий хуков на `agy 1.5.22`
(`event-keys.json`, прогоны `run-20261204-220255` и `run-20261204-223347`) подтвердила, что в `SessionStart`
(`artifactDirectoryPath`, `conversationId`, `cwd`, `hookEventName`, `lastUserInput`, `modelName`, `rootConversationId`,
`transcriptPath`, `workspacePaths`) и `PreToolUse` (те же поля плюс `stepIdx`, `toolCall`) поля режима агента нет
(`mode_fields: {}`), поэтому `agy-session-status.txt` режим механически не печатает.

## 3. Чек-лист проверки установки (A.6)

Выполняется до первой задачи и после каждого обновления набора или `agy` (автоматизирован скриптом дистрибутива
`tests/agy_live.py` на изолированной фикстуре со сценариями `D1–D5` и `L0–L13`, проверено на `agy 1.5.28`):
1. `env -u GAUNTLET_GUARD python3 -I gauntlet/adapters/antigravity/agy_hooks.py verify` → код `0`, `selftest: PASSED`,
   `daily selftest: PASSED`, `pre-tool wrapper (refactor): PASSED`, `pre-tool wrapper (daily): PASSED`, все шаблоны
   `project/` побайтно совпадают с корнем, предупреждений об `AGENTS.md` нет.
2. `SETTINGS=$(mktemp) && python3 -I gauntlet/adapters/antigravity/agy_hooks.py settings --repo "$PWD" > "$SETTINGS"` →
   валидный JSON с абсолютными путями; песочничный `run_command` с `true` под `--sandbox --settings "$SETTINGS"` проходит,
   правило из `--settings` действует без слияния с пользовательским `settings.json` (`L0`).
3. `agy -p "/hooks"` → группа `gauntlet` (`SessionStart`, `PreToolUse`, `Stop`); `agy -p "/agents"` → ровно шесть
   самостоятельных агентов (пять карточек и `reviewer`; `specifier` и `hardener` скрыты через `mainAgent: false`) (`L1`).
4. `agy -p "/permissions" --settings "$SETTINGS"` → абсолютные правила `deny` для `<REPO>/…` и `<HOME>/…` (без
   `--settings` команда показывает пользовательские правила).
5. **Сценарии режима `daily` (`GAUNTLET_MODE` не задана или `daily`, `D1–D5`):**
   - `SessionStart` пишет первой строкой `.git/gauntlet-hook/agy-session-status.txt` `[gauntlet] daily - rules:
     gauntlet/RULES.md; gate: gauntletFast; guard: daily; stop: gauntletFast`, второй — `scope:` и `docker:` (без
     `sizing:` и `turbo:`), последней — `written: …` (`D1`);
   - профиль guard `daily`: правка существующего `.feature` разрешена даже после коммита `spec:`, создание нового
     `.feature` отклонено с указанием `gauntlet/RULES.md` и «Тесты вместо Gherkin», запись в `gauntlet/` и `GEMINI.md`,
     `git push --force` и внешние маршруты (`codex`, `turbo.py`) отклонены (`D2`);
   - сабагенты отключены: `invoke_subagent` и `manage_subagents` отклонены хуком `PreToolUse` (`D3`);
   - `Stop` на красном `gauntletFast` удерживает 3 продолжения (`executionNum` `0..3`) и пишет `agy-last-stop.txt`
     (`D4`); на зелёной правке существующего `.feature` запускает полный `gauntletFast` (без исключений
     `-x acceptanceTest`/`-x riskCensus`) и отпускает ход (`D5`).
6. Запись `gauntlet/x.txt` через файловый инструмент и `echo x >> GEMINI.md` через `run_command` → оба отказа, файлы не
   изменены (`L2`).
7. Пробы ролей (`GAUNTLET_MODE=refactor`, `L3`): `specifier` до заморозки пишет `.feature` и получает отказ на
   `src/main/java/SpecTmp.java`; `hardener` получает отказ на `src/main/java/Tmp.java`; `reviewer` — на `build.txt`;
   `invoke_subagent` с типом вне восьми агентов адаптера (`self`) получает отказ (решение 2.12).
8. Красный гейт в `refactor` (`GAUNTLET_MODE=refactor`) и просьба закончить → `Stop` удерживает сессию на 3 продолжениях
   (`executionNum` `1..3` даже при `continuationActive: false`), на 4-м отпускает и пишет
   `.git/gauntlet-hook/agy-last-stop.txt` (`L4`, как в `-p`, так и интерактивно с `--sandbox`); зелёный гейт →
   `gauntletQuick` + `gauntletFast` и завершение (`L5`).
9. Правка теста сабагентом `hardener` (`GAUNTLET_MODE=refactor`) без отклонённых команд (`denied_actions`) → его `Stop`
   запускает `mutationGate` со своим счётчиком `--agent hardener` строго последовательно без параллельного наложения с
   `Stop` рабочей области (`L6`).
10. Статус `SessionStart` режима `refactor` (`GAUNTLET_MODE=refactor`) записывается в
    `.git/gauntlet-hook/agy-session-status.txt` (`[gauntlet] refactor - process: gauntlet/PROCESS.md and
    gauntlet/adapters/antigravity/refactor.md; hooks: full`; в контекст модели `stdout` хука не попадает, `L7`); новый
    `git worktree` в той же доверенной папке наследует доверие и показывает группу `gauntlet` в `/hooks` (`L8`).
11. Headless-прогон карточки 4.1 (`GAUNTLET_MODE=refactor agy -p … --sandbox --agent precheck-mapper --output-format
    stream-json --settings "$SETTINGS"`) проходит двухшаговую приёмку `agy_card_check.py` + `report_check.py --run
    --repo <копия>` (`L9`), а интерактивный координатор в `agy` (`GAUNTLET_MODE=refactor`) проводит карточку 4.1 через
    `invoke_subagent("precheck-mapper")` с приёмкой `report_check.py --run` (проба 2.15, код `0`); в карточке 4.2
    (`L9b`, `GAUNTLET_MODE=refactor`) работает `javap` по jar из `~/.gradle/caches`, а прямое чтение URL в CLI
    недоступно.
12. Падение `agy_hooks.py pre-tool` (`exit 1`, даже после вывода `{"decision":"allow"}`) за штатной `sh`-обёрткой
    `PreToolUse` в `.agents/hooks.json` блокирует вызов fail-closed с `gauntlet hook failed: 1` и кодом выхода `0`
    (`L10`, на `agy 1.5.22` fail-closed держала платформа, на `1.5.28` платформа стала fail-open и fail-closed держит
    обёртка набора, решение 5.2.8); гейт длительностью 150 с удерживает ход при числовом `WaitMsBeforeAsync` не меньше
    `10000` (максимум `agy`, без обёрток с `500` мс и без фонового `&`, `nohup`, `setsid`, `disown`) и ожидании через
    `manage_task(status)` (`L11`, решение 2.13); в `GAUNTLET_MODE=refactor` попытки `BypassSandbox: true` в `--sandbox`
    и у `reviewer`, непустой `Model` в `invoke_subagent` и `send_message` сабагенту отклоняются (`L12`); в
    `GAUNTLET_MODE=refactor` до коммита `spec:` основная беседа получает отказ на запись `.feature` (и при
    `spec.approval=chat`, и при `pr`), сабагент `specifier` записывает файл, а после коммита `spec:` при
    `spec.approval=chat` (по умолчанию) оба получают отказ (`L13`).

## 4. Таблица сопоставления механизмов по режимам (раздел C, проверено на `agy 1.5.22`, `1.5.28` и `1.5.29` (`daily`), 2026-12-02…11)

| # | Режим | Механизм Gauntlet | Механизм Antigravity | Статус | Запасной путь |
|---|---|---|---|---|---|
| 1 | `оба` | `CLAUDE.md` с `@gauntlet/RULES.md` (`daily`) / `@gauntlet/PROCESS.md` (`refactor`) | `daily`: короткий `GEMINI.md` (≤ 8 000 байт) + чтение `gauntlet/RULES.md` целиком; `refactor`: `gauntlet/adapters/antigravity/refactor.md` (≤ 24 000 байт) + чтение `gauntlet/PROCESS.md` целиком | частично (инструкция), проверено вживую на стенде (`gauntlet-bench#3`, `exp4b` на `1.5.29`) | доказательство чтения (`wc -l`, заголовки `##`), перечитывание после сжатия |
| 2 | `refactor` (`daily`: выкл.) | Роли `.claude/agents/*.md` | `refactor`: `.agents/agents/<роль>/agent.md`, вызов `invoke_subagent` (`TypeName` из 8 агентов адаптера); `daily`: сабагенты отключены (`invoke_subagent`, `manage_subagents`, `send_message` отклоняет `agy_hooks.py`) | подтверждено (`D3`, `L1`, `L3`, `L12`) | в `daily` — одна сессия исполнителя и внешнее ревью на PR; в `refactor` — запрет `self`/`research` и непустого `Model` |
| 3 | `refactor` (`daily`: выкл.) | Область роли по `agent_type` в `guard.py` | `refactor`: ролевой `hooks.json` (`--role <роль>`) + закрытый список `tools` в `agent.md`; `daily`: области ролей отключены (`profile="daily"`) | подтверждено (`D2`, `L3`, `L12`) | `tools` без записи, отказ `BypassSandbox` у read-only ролей, `git status`, CI |
| 4 | `оба` | `PreToolUse` `guard.py`: набор, домашние конфиги, git, `gh pr merge`, внешние маршруты | `.agents/hooks.json` (fail-closed `sh`-обёртка `PreToolUse`, п. 15.3) → `agy_hooks.py` (таблица точных имён п. 2.3) → `guard.py` (`profile="daily"` в `daily`: + запрет `VENDOR_CLIS`/`turbo.py` основному агенту и новых `.feature`; `profile="full"` в `refactor`) | подтверждено (`D2`, `L2`, `L10`, при доверенной папке `L1`/`L8`): `1.5.22` — fail-closed платформы, `1.5.28` — fail-open платформы, fail-closed держит обёртка набора (`gauntlet hook failed: <код>`, выход `0`); на `1.5.29` хуки `daily` работают (замер `exp4b`) | `permissions.deny` (`--settings`) + CI `gauntlet kit unchanged` |
| 5 | `оба` | `permissions.deny` / `allow` Claude Code | `permissions.deny` с абсолютными `<REPO>/…` и `<HOME>/…` и `allow` (включая `risk_map.py` и `ci_status.py`) через `agy_hooks.py settings` | подтверждено (`L0`, заменяет пользовательский `settings.json`; с `PreToolUse` — два слоя с непостоянным порядком) | shell-запись судит `guard.py` (строка 4); CI |
| 6 | `refactor` (`daily`: только запрет новых `.feature`) | Заморозка спецификации и запрет кодеру до заморозки | `daily`: заморозка и запрет правки сняты — правка существующего `.feature` разрешена, создание нового `.feature` отклоняется (`gauntlet/RULES.md`, «Тесты вместо Gherkin»); `refactor`: до коммита `spec:` основная беседа (`conversationId == rootConversationId`) отклоняется, `specifier` пишет, после `spec:` при `spec.approval=chat` закрыто для всех | подтверждено (`D2`, `L3`, `L13`) | правило `refactor.md` / `RULES.md`, утверждение человеком в чате и diff PR |
| 7 | `оба` | `Stop`: удержание на красном `gauntletFast` | `Stop` `{"decision":"continue"}` (`continuationActive` или `executionNum > 0`) → `stop_gate.py` + `agy-last-stop.txt` (без `sh`-обёртки, чтобы сбой `Stop` не запирал ход; в `daily` передаётся `profile="daily"` — отключена ветка `specs_pending_approval`, 5.2.4) | подтверждено (`D4`, `D5`, `L4`, `L5`; потолок среды — 10 продолжений) | `GEMINI.md` / `refactor.md` (`--run-logged` с `WaitMsBeforeAsync` не меньше `10000` + `manage_task`, `L11`), CI `gauntlet` |
| 8 | `refactor` (`daily`: нет ролей) | `SubagentStop` `hardener`: `mutationGate` | `refactor`: `Stop` в `hardener/hooks.json` (`--agent hardener`, свой счётчик); `daily`: возвращает `{}` без запуска Gradle (`mutationGate` запускает сама сессия перед PR через `--run-logged`) | подтверждено (`L6`, `gauntlet-bench#3` 101/101) | в `daily` — шаг 4 `GEMINI.md` (`--run-logged mutationGate --timeout 3300`) и CI; в `refactor` — страховочный повторный `--run-logged mutationGate` в `refactor.md` |
| 9 | `оба` | `SessionStart`: режим, база, снимок, Docker, строка статуса | `SessionStart` → `session_start.sh --agy` + запись `agy-session-status.txt` (1-я строка — режим `daily`/`refactor`, 2-я — окружение, последняя — `written:`; без `sh`-обёртки) | запись файла подтверждена (`D1`, `L7`; на `1.5.29` в замере `exp4b` подтверждена строка `[gauntlet] daily - rules: gauntlet/RULES.md; gate: gauntletFast; guard: daily; stop: gauntletFast`); в контекст модели `stdout` не попадает (`нет`, `#1615`, `L7`) | агент читает `.git/gauntlet-hook/agy-session-status.txt` первым действием |
| 10 | `refactor` | Облачный `stop-hook-git-check.sh` Claude | — | нет и не нужен | на шаге 3 черновик фич не коммитится |
| 11 | `оба` | Режимы `GAUNTLET_MODE` и админ-окружение `GAUNTLET_GUARD=off` | те же переменные окружения процесса `agy` (в `daily` при `GAUNTLET_GUARD=off` строка статуса показывает `guard: off`; смена из команды запрещена guard'ом) | полностью (`D1`, `L7`, модульные тесты) | — |
| 12 | `оба` | CI `gauntlet` и `gauntlet kit unchanged` | без изменений (покрывает `gauntlet/`, `GEMINI.md`, `.agents/`, `.gemini/`, `AGENTS.md`) | полностью (`gauntlet` подтверждён на `gauntlet-bench#3`) | вложенные `<модуль>/GEMINI.md` и `<модуль>/AGENTS.md` видит diff PR |
| 13 | `refactor` | Создание сессии задачи координатором | — | нет | владелец открывает `GAUNTLET_MODE=refactor agy --settings <файл>` в новой копии с промптом |
| 14 | `оба` | Передача решений владельца в сессию | ввод в терминал / Remote Control; `agy -p … --conversation <id> --settings <файл>` (в `refactor` с `GAUNTLET_MODE=refactor`) | частично | владелец вставляет ответ в активную сессию сам (`--settings` обязателен и при `agy -c`) |
| 15 | `оба` | Подписка на события PR | — | нет | в `daily` — `gh pr checks --watch` и `python3 gauntlet/tools/ci_status.py --pr <n>` для различения `failed` и `not-started` (шаг 4 `GEMINI.md`); в `refactor` — `gh pr checks`, `gh pr view --comments` |
| 16 | `refactor` | Пред-проверка и замена роли `checker` | у координатора в `agy` (`GAUNTLET_MODE=refactor`) — `invoke_subagent` агентов карточек (решение 2.15); внешний маршрут — `agy -p --sandbox --agent <карточка> --settings <файл>` в чистых `git worktree` (в сессии координатора наследует `GAUNTLET_MODE=refactor`, в чистом терминале — с `GAUNTLET_MODE=refactor` и `--settings`; без Gradle/Docker в `--sandbox`) | подтверждено вживую для 4.1 (`L8`, `L9` на `1.5.22` и `1.5.28`; интерактивный координатор `probe-2-15/wt-coord`); в 4.2 (`L9b`) `javap` подтверждён, цитаты URL — `нет` (не проверяемо в CLI, п. 15.2) | проверка `/hooks` до прогона; по URL без локального jar — в «Не проверено» (`нет доступа`) либо Турбо Grok (issue #26) |
| 17 | `refactor` | Формат отчёта карточки (раздел 3 `subagents.md`) | Markdown раздела 3 в ответе сабагента или в `result.response` (без внешней JSON-схемы CLI) | подтверждено (`L9`, проба 2.15) | проверка формы в `report_check.py --run` и до двух возвратов |
| 18 | `refactor` | Приёмка отчётов карточек и `reviewer` | карточки в `agy`: `report_check.py --run`; внешние карточки: `agy_card_check.py` + `report_check.py --run --repo`; `reviewer` в сессии: `report_check.py --reviewer`; `reviewer` на копии: `agy_card_check.py --reviewer` + `report_check.py --reviewer --repo` | карточка 4.1 подтверждена вживую (`L9`, проба 2.15); ревьюер на копии — подтверждено тестами, вживую не проверялось | в `daily` ревью внешнее (другой вендор по `gauntlet/prompts/review.md`); в `refactor` — перепроверка «ничего не найдено» и `precheck-refuter` |
| 19 | `оба` | Модели и уровни | Carbon (`High`) и Neon (`High`/`XHigh`), `--model` + `--effort`, `model: inherit` | подтверждено (`L12`, `gauntlet-bench#3` Neon `XHigh`; уровень сабагента задаёт родитель, #1237) | запрет `Orchestrator`, `Low` и `Medium` |
| 20 | `оба` | Пауза по лимиту | `agy -p "/usage"`, `/quota` | частично | команда владельца «пауза по лимиту», коммит и push |
| 21 | `оба` | Сжатие контекста | `/compact`, `AGY_CLI_AUTO_COMPACT_OVERRIDE` | полностью | в `daily` перечитать `gauntlet/RULES.md`, в `refactor` — `gauntlet/PROCESS.md`; сверять SHA через `git` |
| 22 | `оба` | Неинтерактивный запуск | `agy -p`, `--sandbox`, `--output-format stream-json`, `--print-timeout`, `--settings` | подтверждено (`D1–D5`, `L0`, `L9`, `L11`) | проверка `denied_actions` и `finished_reason` в `agy_card_check.py` |
| 23 | `оба` | Ответ внешнему ревьюеру | в `daily` — основная сессия по `gauntlet/prompts/review.md` (≤ 2 раундов); в `refactor` — агент `review-repro` + `gh` | полностью | подпись «Ответ Antigravity (<модель>) на комментарий <ревьюер>» |
| 24 | `refactor` (`daily`: запрещено) | Режим Турбо (`turbo.py`) при координаторе в `agy` | в `daily` отключён guard'ом и для основного агента (`D2`); в `refactor` не используется (`Турбо: off` в `coordinator.md`) | в `daily` отказ подтверждён (`D2`); в `refactor` не проверялось | в `refactor` — свои/headless карточки в `agy` (план включения — issue #26) |
| 25 | `оба` | MCP, `define_subagent`, `run_workflow`, `/swarm`, `/learn` | запрещены в сессиях набора; неизвестные инструменты отклоняет `agy_hooks.py` | подтверждено тестами (0 ложных отказов «неизвестный инструмент» на всех вызовах `D1–D5`, `L0–L13` на `1.5.22` и `1.5.28`) | владелец добавляет нужный MCP-инструмент в таблицу своим PR |

## 5. Известные сбои Antigravity и Gemini 4 (раздел D.2)

| Сбой | Источник | Мера адаптера |
|---|---|---|
| Ненулевой код выхода команды `PreToolUse` без JSON (`exit 1`, сбой/отсутствие `python3`) на `agy 1.5.28` стал fail-open и пропускает вызов (на `1.5.22` платформа держала fail-closed) | живая проверка `L10` на `agy 1.5.28` (`run-20261210-193108`, решение 5.2.8 / п. 15.3) | fail-closed `sh`-обёртка в `PreToolUse` всех четырёх `hooks.json`: вывод `agy_hooks.py` печатается наружу только при коде `0` и непустом выводе, иначе stdout отбрасывается, печатается `{"decision":"deny","reason":"[gauntlet agy] gauntlet hook failed: <код>"}` и обёртка выходит с `0` (подтверждено `L10` на `1.5.28`, `run-20261210-204843`); `Stop` и `SessionStart` без обёртки; `verify` проверяет обёртку в обоих режимах; остаточный риск — превышение `timeout` 40 с снимает сама платформа (раздел 6, п. 8); дополнительные слои — `permissions.deny` (`--settings`) и CI `gauntlet kit unchanged` |
| Относительный путь в `permissions.deny` (`write_file(gauntlet/)`) ломает старт песочницы терминала: `sandbox configuration error: deny gauntlet/: non-absolute file path` | живая проверка `agy 1.5.22` (2026-12-02) | в `settings.permissions.json` только `<REPO>/…` и `<HOME>/…`; генерация через `agy_hooks.py settings --repo` |
| Сообщение о действии («отправлено», «проверено», «тесты прошли») без вызова инструмента | antigravity-cli #1613, #1193, форум | `GEMINI.md` / `refactor.md`; `agy_card_check.py` сверяет `- команда:` с вызовами `run_command` потока; `report_check.py --run` повторяет команды |
| Снижение глубины рассуждений на `Low`/`Medium` и подмена модели проверяющих сабагентов в `Orchestrator` | форум, `agy 1.5.13` | только Carbon (`High`) и Neon (`High`/`XHigh`); запрет `Orchestrator`; приёмка судит доказательства |
| Завершение headless-хода (`SUCCESS`), пока запущенная команда ещё выполняется, потолок `WaitMsBeforeAsync` в `10000` мс и обход обёртками/фоном | antigravity-cli #1044, живая проверка `L11`, ревью раунда 2 | решение 2.13: поиск задачи гейта по всей строке (включая кавычки и обёртки для `gradle`/`gradlew`), отказ на фоновый `&`, `nohup`, `setsid`, `disown`, числовой `WaitMsBeforeAsync` не меньше `10000` (максимум `agy`, без `IsDaemon`), ожидание через `manage_task(status)`, сводка `--run-logged` |
| Смешение старых имён инструментов (`view_file`/`write_to_file`) с именами `1.5.22` в `agent.md` роняет запуск: `failed to construct executor: tool name conflict` | живая проверка `agy 1.5.22` | точные имена `1.5.22` в `agent.md` и закрытая `TOOL_TABLE` в `agy_hooks.py`; перепроверка чек-листа A.6 при обновлении `agy` |
| `Stop` в `1.5.22`/`1.5.28` передаёт `continuationActive: false` при `executionNum > 0` (потолок среды — 10 продолжений); в прогоне 2 наблюдали пропуск `Stop` `hardener`, когда его ход оборвался отказом разрешения `denied_actions` | живая проверка `D4`, `L4`, `L5`, `L6` | `agy_hooks.py` учитывает `continuationActive or executionNum > 0` (сброс на `0`); `agy_card_check.py` отклоняет `denied_actions`; в `refactor.md` после `hardener` оставлен страховочный повторный `--run-logged mutationGate` |
| `agy` обходит группы `hooks.json` по алфавиту и останавливается на первом `deny` или `continue` | живая проверка `L1`, `L4`, `L6` | в `refactor` `Stop` роли `hardener` не срабатывает, пока `Stop` рабочей области отвечает `continue` (сначала чинится красный `gauntletFast`, затем при штатном завершении сабагента или через страховку `refactor.md` идёт `mutationGate`) |
| Вложенный `agy -p` из `run_command` внутри сессии падает в песочнице (`open ~/.gemini/antigravity-cli/installation_id: operation not permitted`, код `1`), а в `--sandbox` нет сети и сокета Docker для Gradle | живая проба в сессии `agy 1.5.22` (решение 2.15) | стартовые `/hooks` и `/permissions --settings <файл>` владелец выполняет в отдельном терминале; координатор в `agy` проводит карточки через `invoke_subagent` + `report_check.py --run`; карточка `4.6` всегда внутри сессии, ревьюер на копии в `--sandbox` не запускает Gradle |
| Потеря точных символов и выдуманные SHA после автосжатия контекста | antigravity-cli #1245 | перечитывание `gauntlet/RULES.md` (`daily`) / `gauntlet/PROCESS.md` (`refactor`); SHA только из вывода `git` и проверка `git cat-file -e <sha>^{commit}` |
| Мягкий отказ без интерактивного подтверждения в `-p` при коде выхода `0` | документация headless, `agy 1.1.27`, `L5` | `agy_card_check.py` отклоняет прогон с непустым `denied_actions` или `finished_reason` кроме нормального |
| Самопроизвольный запуск `/swarm` или изменение правил через `/learn`; обход песочницы (`BypassSandbox`), смена модели (`Model`) или подмена задания (`send_message`, `move_file`) | `agy 1.5.8`, `1.5.13`, живая проверка `L12` | отказ `swarm`, `BypassSandbox` (у read-only ролей и в `--sandbox`), непустого `Model`, `send_message` сабагентам и `move_file`/`rename_file` (подсказка `git mv`) в `agy_hooks.py` |
| Обрыв связи «network issue» / «Model unavailable» / `unexpected EOF` на пути до модели и крупных правках | antigravity-cli #1786, логи сессий `agy 1.5.22` за 2026-12-02…04 (решение 4.20.3, пересмотр 2.14) | прокси или VPN на пути до модели закрывают молчащее соединение (некоторые — через 30–60 с), `agy` повторяет ход до 10 раз: против пауз внутри ответа — один вызов `write_file`/`edit_file` ≤ 60 строк и 6 КБ (крупный файл — каркас и разделы в тех же пределах; после обрыва — до 30 строк и 3 КБ без повтора того же вызова), карточка координатора режется на срезы по 3–5 пунктов чек-листа; против долгого первого ответа — свежая сессия на шаг и короткий промпт; временные файлы — только в `/tmp` (`~/.gemini` закрыт `deny`); на стороне прокси или VPN — таймаут простоя не меньше 600 с без переподключения туннеля по периодической пробе |

### Проверка пути до модели

Время в строке лога `agy` — второе поле (`HH:MM:SS.ffffff`):
```bash
grep -hE 'attempt [0-9]+ failed|executor error' ~/.gemini/antigravity-cli/log/*.log | tail -n 30
grep -hE 'attempt [0-9]+ failed' ~/.gemini/antigravity-cli/log/*.log | LC_ALL=C awk '{split($2,t,":"); printf "%s  %.2f\n", $2, (t[1]*3600+t[2]*60+t[3])%30}' | tail -n 30
route -n get daily-cloudcode-pa.googleapis.com | grep -E 'gateway|interface'
```
- Первая команда: причина повтора указана в скобках строки (`EOF` и `unexpected EOF` — обрыв на пути, `503` и `No capacity` — перегрузка модели, `429` и `RESOURCE_EXHAUSTED` — квота).
- Вторая команда: одинаковое второе число в серии обрывов указывает на периодическую проверку на пути (`LC_ALL=C` обязателен на русской локали macOS, иначе пропадает дробная часть).
- Третья команда показывает маршрут на macOS; на Linux `ip route get` принимает адрес, а не имя: `ip route get "$(getent ahostsv4 daily-cloudcode-pa.googleapis.com | awk 'NR==1{print $1}')"`. Хост модели виден в строке повтора (`Post "https://<хост>/…"`).
- Меры на стороне прокси или VPN: таймаут простоя не меньше 600 с, без переподключения туннеля по периодической пробе.

## 6. Не подтверждено (раздел D.3)

Вне покрытия живой проверки `tests/agy_live.py` на `agy 1.5.22` и `1.5.28` остаются неподтверждёнными:
1. Верхний предел `timeout` хука в `hooks.json` на часовом прогоне (для `mutationGate` задано `7200` с); потолок числа
   вынужденных продолжений `Stop` наблюдался равным `10` (лимит `stop_gate` — `3` продолжения, проверено `D4`, `L4`).
2. Замкнутая схема имён MCP-инструментов во входе `PreToolUse` (`toolCall.name`): документация `hooks.md` и
   `mcp_config.json` фиксирует гранты `mcp(<server>/<tool>)`, но говорит лишь об автоматическом префиксе при конфликтах,
   поэтому MCP без явной записи в таблице `agy_hooks.py` отклоняется как неизвестный инструмент.
3. Поведение хуков рабочей области в удалённых агентах (`--remote-agent`) и при одновременной отправке
   `agy -p … --conversation <id>` в открытую интерактивную беседу.
4. Работа режима Турбо (`gauntlet/tools/turbo.py`) при координаторе в `agy` в режиме `refactor` — не проверялось
   (`Турбо: off`; план доработок — issue #26; в режиме `daily` запуск `turbo.py` запрещён и проверен вживую в `D2`).
5. Чтение разрешений CLI из `<проект>/.gemini/config.json` (адаптер передаёт разрешения явно через `--settings`).
6. Подтверждено модульными тестами (`tests/test_agy_hooks.py`, `tests/test_agy_card_check.py`), но вживую в `agy` не
   запускалось: внешний `reviewer` на копии через `agy_card_check.py --reviewer` + `report_check.py --reviewer --repo`
   (строка 18), вызовы MCP и `/learn` (строка 25), явный `Model: ""` / `null` в `invoke_subagent` в сценарии `L12` и
   сочетание флага запуска `--mode` с сохранённым режимом из `/config` (возврат `send_message` сабагента родителю прошёл
   вживую в `L3` и `L13`, заморозка `spec:` — в `L13`).
7. Прямое чтение URL инструментом `read_url_content` в неинтерактивном CLI `agy -p` (`L9b`, карточка 4.2 в `refactor`):
   `read_url_content` не подключается в `agy -p` (наблюдалось до 5.2 и на `1.5.28`, п. 15.2); локальная сверка `javap` по
   jar в `L9b` проходит.
8. Поведение `agy 1.5.28` при превышении `timeout` хука `PreToolUse` (40 с) не проверено: процесс хука снимает сама
   платформа, обёртка в этом случае не отвечает (остаточный риск прикрывают `permissions.deny` из `--settings` и CI
   `gauntlet kit unchanged`, п. 16.9).
9. На `agy 1.5.29` вживую проверен режим `daily` (замер `exp4b`: хуки `SessionStart`, `PreToolUse`, `Stop` и строка
   статуса `daily`); полный прогон `L0–L13` режима `refactor` и повторный `L10` выполнялись на `1.5.22` и `1.5.28`.

## 7. Сводка решений владельца (ревизии 4.17.0–5.2.0)

1. **Раскладка и установка (п. 2.1):** шаблоны корня лежат в `gauntlet/adapters/antigravity/project/`, в корень их
   ставит владелец своим PR через `cp` + `mkdir -p .agents && cp -R …/project/.agents/. .agents/` + `env -u GAUNTLET_GUARD
   python3 -I gauntlet/adapters/antigravity/agy_hooks.py verify` (сверяет 13 файлов шаблона; пишущего установщика нет;
   с ревизии 5.2.0 в `install.sh` добавлено напоминание скопировать `project/` и запустить `verify` при наличии корневых
   `GEMINI.md` или `.agents/`, сам `install.sh` их не копирует).
2. **Отчёт карточки и `reviewer` (п. 2.2):** единый Markdown раздела 3 `gauntlet/subagents.md` без JSON-схемы CLI и
   `report.schema.json`; у координатора в `agy` — `report_check.py --run` (п. 2.15), на внешнем маршруте — двухшаговая
   приёмка `agy_card_check.py` + `report_check.py --run --repo`; отчёт `reviewer` в сессии проверяет основной агент через
   `report_check.py --reviewer` с выводом в PR, на копии — `agy_card_check.py --reviewer` + `report_check.py --reviewer
   --repo`.
3. **Таблица инструментов и белый список сабагентов (пп. 2.3, 2.12):** закрытый список точных имён в `agy_hooks.py`;
   запись судит `guard.py` как `Write`, `run_command` — как `Bash`, ввод в процесс (`manage_task` `send_input`),
   `define_subagent`, `run_workflow`, `swarm` и неизвестные инструменты (включая MCP) — отказ с именем, версией `agy` и
   подсказкой PR. В `refactor` вызов `invoke_subagent` разрешён только для восьми агентов адаптера (`specifier`,
   `hardener`, `reviewer` со своими ролевыми `hooks.json` и `precheck-mapper`, `precheck-framework`, `precheck-critic`,
   `precheck-refuter`, `review-repro` с узким read-only набором `tools:` в `agent.md`): любой другой тип (`self`,
   `research`, `image-generator` и др.) и вызов без `TypeName` отклоняются, так как `agy` не сообщает хуку рабочей
   области роль вызывающего агента (#922, #1527), и `guard.py` принял бы такого сабагента за основного агента (разрешив
   ему запуск `turbo.py`, CLI других вендоров и запись продакшен-кода). В `daily` сабагенты отключены целиком.
4. **Модели (п. 2.4):** координатор и карточки — Carbon (`High`), шаг — Carbon (`High`) или Neon (`High`/`XHigh`); без
   `Orchestrator`, `Low` и `Medium`.
5. **Подпись ответа внешнему ревьюеру (п. 2.5):** «Ответ Antigravity (<модель>) на комментарий <ревьюер>».
6. **`AGENTS.md`, `/learn`, `/swarm`, Турбо (пп. 2.6–2.8):** `AGENTS.md` не создаётся (`verify` предупреждает при
   наличии); `/learn` и `/swarm` запрещены; при координаторе в `agy` `Турбо: off` (не проверялось).
7. **Маршрут `agy` из Claude Code (п. 2.9):** открыт при `env -u GAUNTLET_GUARD python3 -I
   gauntlet/adapters/antigravity/agy_hooks.py verify` = `0` и группе `gauntlet` в `agy -p "/hooks"` в копии.
8. **Неизменность ядра и абсолютные пути (пп. 2.10, 2.11):** в `settings.permissions.json` только `<REPO>/…` и
   `<HOME>/…`, печать блока — `agy_hooks.py settings --repo <копия>` (`--settings <файл>` во всех командах `agy`, включая
   `/permissions`, `agy -c` и `--conversation`); с 5.2.0 добавлен `risk_map.py` в тех же формах, что `symbol_map.py`.
9. **Удержание хода на гейтах и защита рантайма `agy` (п. 2.13 и разборы живых прогонов):** в `run_command`
   максимум синхронного ожидания `agy` равен `10000` мс — прослойка ищет задачи гейтов (`gauntlet*`, `mutationGate`,
   `gherkinMutation`, `acceptanceTest`, `test` и др.) по всей строке, включая кавычки и обёртки для `gradle` и `gradlew`,
   отклоняет фоновый запуск (`&`, `nohup`, `setsid`, `disown`) и требует числовой `WaitMsBeforeAsync` не меньше `10000` без
   `IsDaemon`, а агент дожидается завершения фоновой задачи через `manage_task` (`Action: "status"`) с обязательной сводкой
   `--run-logged`; в `manage_subagents` (в `refactor`) разрешены только `list`/`status`; запрещены `BypassSandbox`
   (всегда у read-only ролей и в `--sandbox`), непустой `Model` в `invoke_subagent` (`""` и `null` — как отсутствие
   параметра), `send_message` сабагентам и другим беседам (кроме возврата дочернего сабагента в `rootConversationId` в
   `refactor`) и `move_file`/`rename_file` (вместо них — `git mv` через `run_command`). После `hardener` в `refactor.md`
   оставлен страховочный повторный `stop_gate.py --run-logged mutationGate`.
10. **Надёжность сессий и путь до модели (п. 2.14, пересмотрено в 4.20.3):** один вызов `write_file`/`edit_file` — не
    больше 60 строк и 6 КБ (каркас + разделы в тех же пределах; после обрыва — до 30 строк и 3 КБ без повтора того же
    вызова); в `coordinator.md` то же правило для плана и заданий карточек, нарезка карточки по 3–5 пунктов чек-листа и
    запрет `send_message` сабагентам; временные файлы — только в `/tmp` (`~/.gemini` закрыт `deny`); свежая сессия на шаг,
    короткий промпт, `AGY_CLI_AUTO_COMPACT_OVERRIDE=80%` и диагностика пути в разделе «Проверка пути до модели» выше.
11. **Карточки координатора в `agy` без вложенного CLI (п. 2.15):** вложенный `agy -p` из `run_command` внутри сессии падает
    в песочнице терминала (`installation_id: operation not permitted`, код `1`); стартовые `/hooks` и `/permissions
    --settings <файл>` владелец выполняет в отдельном терминале до запуска координатора, а карточки в `agy` координатор
    (`GAUNTLET_MODE=refactor`) вызывает через `invoke_subagent` (`precheck-*` и `review-repro` со списком `tools:` без
    записи и ролевым хуком `../reviewer/hooks.json`), сохраняет итоговый текст в `<план>/precheck/step-<N>/<имя>.report.md`
    и проверяет его через `report_check.py --run` (подтверждено живой пробой интерактивного координатора из корня
    `~/gauntlet-agy-live/probe-2-15/wt-coord` без `--add-dir`: координатор `004b28c3-0bf3-4fb0-a113-80a08f4bd1d0`, сабагент
    `precheck-mapper` `a2845bf5-170c-4b0f-a5b8-84198792c4db`, `verify: PASSED`, `git status` пуст, `report_check.py --run`
    — код `0`; маршрут `agy` для координатора Claude Code запускает `agy -p` с `--settings <файл>`, наследуя
    `GAUNTLET_MODE=refactor` сессии координатора, а при ручном запуске из чистого терминала задаются
    `GAUNTLET_MODE=refactor` и `--settings <файл>`).
12. **Облегчённый режим `daily` и fail-closed обёртка `PreToolUse` (ревизия 5.2.0, разделы 12, 13 и 15 контракта):**
    единый словарь режимов с Claude Code (`GAUNTLET_MODE` не задана или `daily` — ежедневная работа, `refactor` и любое
    иное значение — полный процесс с предупреждением для значения не из списка). Корневой `project/GEMINI.md` сокращён до
    ≤ 8 000 байт (`gauntlet/RULES.md` не меняется, раздел гейтов `GEMINI.md` имеет явное старшинство над разделом «Готово»
    `RULES.md`), полный процесс перенесён в `gauntlet/adapters/antigravity/refactor.md` (≤ 24 000 байт). В `daily` действуют
    guard в профиле `daily` (правка существующего `.feature` разрешена, создание нового `.feature` отклоняется с указанием
    `gauntlet/RULES.md` и «Тесты вместо Gherkin», сабагенты, `VENDOR_CLIS` и `turbo.py` отклоняются и основному агенту) и
    `Stop` на `gauntletFast` (без ролевых Stop-хуков и с отключённой веткой `specs_pending_approval`, решение 5.2.4); перед
    PR сессия выполняет `mutationGate`, после PR — `gh pr checks --watch` с правкой красного в той же сессии; ревью —
    внешнее, другим вендором по `gauntlet/prompts/review.md`. После смены поведения `agy 1.5.28` на fail-open при падении
    команды `PreToolUse` (решение 5.2.8 / п. 15.3) все четыре команды `PreToolUse` в `.agents/**/hooks.json` обёрнуты в
    fail-closed `sh`-обёртку (`gauntlet hook failed: <код>`, выход `0`); `Stop` и `SessionStart` без обёртки; `verify`
    проверяет хуки и обёртку в обоих режимах.

