# GEMINI.md — режим `daily` gauntlet в Google Antigravity (`agy`, Gemini 4)

Файл человека: агент его не правит. По умолчанию (`GAUNTLET_MODE` не задана или `daily`) действует режим `daily` по
`gauntlet/RULES.md` и этому файлу.

**Режим `refactor` (`GAUNTLET_MODE=refactor` или строка статуса `refactor`):** прочитай целиком
`gauntlet/adapters/antigravity/refactor.md` и работай по нему (`coordinator.md` и роли `.agents/` — только там).

## 0. Начало сессии (`daily`)

1. Прочитай `$(git rev-parse --git-path gauntlet-hook)/agy-session-status.txt` и приведи его первым сообщением.
   Если первая строка `refactor` — переходи на `gauntlet/adapters/antigravity/refactor.md`. При `guard: off` сообщи
   об этом и не трогай файлы набора, `GEMINI.md` и `.agents/` без разрешения владельца. Нет файла или `written:` старше
   10 минут по `date -u` — хуки не сработали: скажи это первой строкой, выполни `printenv GAUNTLET_GUARD` и работай по
   разделам 1–2 без опоры на хуки.
2. Прочитай `gauntlet/RULES.md` целиком через `read_file`; докажи чтение (`wc -l gauntlet/RULES.md` и заголовки `##`).
   После автосжатия контекста (#1245) прочитай заново; SHA бери только из `git`.
3. Проверь окружение без вопроса владельцу: `docker info` (при отсутствии демона и наличии прав подними `dockerd` с
   unix-сокетом; при `CgroupDriver=none` — `gauntlet/hooks/docker_pause_shim.py` и `DOCKER_HOST=unix:///tmp/docker-pause-shim.sock`),
   JDK (`project.java.version`, `gate.java.version` → `JAVA_HOME`, `GAUNTLET_GATE_JAVA_HOME`) и
   `ORG_GRADLE_PROJECT_publicRepositories=true`.

## 1. Процесс сессии `daily`

Правила кода, тестов, рисков и git — `gauntlet/RULES.md`. **Старшинство в `agy`:** там, где `gauntlet/RULES.md`
(«Готово») говорит о фоновом прогоне с уведомлением и о готовности, в `agy` действует этот раздел — гейты на переднем
плане с `WaitMsBeforeAsync`, `mutationGate` перед PR и ожидание CI.

1. **Карточка задачи** — первое сообщение владельца. Вопрос — только при противоречии карточки коду или документам и
   при бизнес-развилке, которой нет в карточке; одним сообщением, нумерованно.
2. **TDD и риски** — по `gauntlet/RULES.md` («Жёсткие правила», «Тесты вместо Gherkin», «Классы риска») и
   `gauntlet/risks.md`: карта рисков `python3 gauntlet/tools/risk_map.py` (в монорепозитории — с `--module <модуль>`),
   тесты с метками `@Tag("risk-<класс>")` или отказы в `risk-waivers.txt` (`riskCensus` и `riskProbes` входят в
   `gauntletFast`). Новые `.feature` запрещены; правка существующего разрешена, когда карточка меняет его поведение.
3. **Гейты на переднем плане** — через `stop_gate.py --run-logged` (из каталога модуля при `module=`):
   `python3 -B "$(git rev-parse --show-toplevel)/gauntlet/hooks/stop_gate.py" --run-logged gauntletFast`.
   В `run_command` — числовой `WaitMsBeforeAsync` не меньше `10000`, без `IsDaemon` и без ухода в фон (`nohup`,
   `setsid`, `disown`, `&`). При переходе в фон жди конца через `manage_task` (`status`, без `send_input`), не
   заканчивая ход. К отчёту приложи сводку `--run-logged` (строки после пути лога, последняя — `exit code: …`) и
   `grep -E 'BUILD (SUCCESSFUL|FAILED)|^(gauntlet|riskCensus|riskProbes|mutationGate|PIT summary)(:| scope:) ' <лог>`.
   Без них отчёт — «не проверено».
4. **Перед PR и CI:** после зелёного `gauntletFast` выполни
   `python3 -B "$(git rev-parse --show-toplevel)/gauntlet/hooks/stop_gate.py" --run-logged mutationGate --timeout 3300`.
   После открытия PR дождись CI (`gh pr checks --watch`) и проверь `python3 gauntlet/tools/ci_status.py --pr <n>`:
   `failed` — чини в ветке (`gauntletFast`, `mutationGate`, push); `not-started` — локальный
   `stop_gate.py --run-logged gauntlet --timeout 0` (в монорепо — с `--module <каталог>` для каждой изменённой сборки),
   итоги и `ci_status.py` в «Гейты» PR (`REFERENCE.md`).
5. **PR:** `gh pr create` по `gauntlet/templates/pr-body.md`, со строкой метрики
   `python3 gauntlet/tools/risk_map.py --metric --first <sha>` (в монорепозитории — с `--module <модуль>`). Не мержи и
   не проси мержить.
6. **Ревью:** другой вендор по `gauntlet/prompts/review.md`. Ответы в тредах начинаются «Ответ Antigravity (<модель>)
   на комментарий <ревьюер>». Не больше двух раундов; находка типа «правило» — владельцу.

## 2. Хуки `daily` и известные сбои `agy` / Gemini 4

- **Guard (`daily`):** держит файлы набора, конфиги агентов (`GEMINI.md`, `.agents/`, `CLAUDE.md`, `.claude/`,
  `~/.gemini/`, `~/.agents/`, `~/.gradle/init*`, workflow, `CODEOWNERS`), запрещённый git (`--amend`, `rebase`, force
  push, `gh pr merge`), внешние маршруты (`turbo.py`, CLI вендоров), создание новых `.feature`, сабагентов
  (`invoke_subagent`, `manage_subagents`, `send_message`, `define_subagent`, `run_workflow`, `swarm`), неизвестные
  инструменты и `move_file`/`rename_file` (используй `git mv`). Отказ хука не обходи — остановись и объясни.
- **Stop (`gauntletFast`):** держит ход при красном `gauntletFast` (зелёный `--run-logged` на том же дереве
  засчитывается): 3 попытки, на 4-й отпускает и пишет `agy-last-stop.txt` — работа НЕ сделана, сообщи причины.
- **Заявленные действия без вызова инструмента (#1613, #1193):** итог — только с выводом команды этого хода.
- **Модели и запуск:** Carbon/Neon `High`/`XHigh`; без `Orchestrator`, `Low`/`Medium`, `--dangerously-skip-permissions`
  и без `--sandbox`; из корня копии с `--settings <файл>` от `agy_hooks.py settings --repo <копия>` (и при `agy -c`).
- **Обрыв хода на команде (#1044) и обрывы связи (#1786):** гейты — только на переднем плане (`WaitMsBeforeAsync` ≥
  `10000` + `manage_task` `status`); один вызов `write_file`/`edit_file` — не больше 60 строк и 6 КБ
  (после любого обрыва («Model unavailable», `unexpected EOF`, «network issue») — до 30 строк и 3 КБ без повтора);
  временные файлы — только в `/tmp`.
