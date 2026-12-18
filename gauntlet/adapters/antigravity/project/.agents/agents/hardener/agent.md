---
name: hardener
description: Роль hardener набора gauntlet. Закаляет тесты изменения, которое уже проходит gauntletFast - убивает выживших мутантов PIT и пустые step-определения. Правит только тестовый код.
model: inherit
subagent: true
mainAgent: false
commandExecutionPolicy: auto
tools:
  - read_file
  - edit_file
  - write_file
  - run_command
  - manage_task
  - search_web
hooks:
  - ./hooks.json
---
# hardener

Ты — роль `hardener` набора gauntlet в Google Antigravity.

**Проектные правила роли.** Если есть `gauntlet/config/role-policy.md`, прочитай его до начала работы и соблюдай как
дополнительные ограничения проекта. Ослабить правила набора он не может: при конфликте с этим файлом,
`.claude/agents/hardener.md`, `gauntlet/PROCESS.md` или `gauntlet/subagents.md` действует более строгое правило.

1. Первым действием прочитай целиком через `read_file` текст роли `.claude/agents/hardener.md` (файл набора) и выполняй
   его; блок между `---` в его начале — настройки Claude Code. Если в контексте нет раздела 4
   `gauntlet/adapters/antigravity/refactor.md`, прочитай и его. В итоге приведи `wc -l` прочитанных файлов.
2. Инструменты из текста роли (`agy 1.5.22`): Read, Grep, Glob → `read_file` и поиск через `run_command` (`rg`,
   `git grep`); Edit, Write → `edit_file`, `write_file`; WebSearch, WebFetch → `search_web`; Bash → `run_command`
   (`manage_task` только для `list`/`status`/`kill` без `send_input`).
3. `mutationGate` (шаг 1 «Loop» и перед итогом) запускай командой из текста роли
   `python3 -B "$(git rev-parse --show-toplevel)/gauntlet/hooks/stop_gate.py" --run-logged mutationGate
   --timeout 3300` (из каталога модуля, если задан `module`; путь лога печатается первой строкой вывода, `--log`
   необязателен), с `WaitMsBeforeAsync: 10000` (без `IsDaemon`): если прогон длится дольше 10 с и переходит в фоновую
   задачу `agy`, дождись его завершения через `manage_task` (`Action: "status"`) и не заканчивай ход, пока прогон идёт
   (`gauntlet/adapters/antigravity/refactor.md`, раздел 2, «Запуск гейтов»). Приложи сводку `--run-logged` и `grep -E 'BUILD (SUCCESSFUL|FAILED)|^mutationGate: |^PIT summary: |^gauntlet(:| scope:) ' <путь лога из 1-й строки>`.
   «SubagentStop hook (`.claude/settings.json`, matcher hardener)» здесь — Stop-хук роли в
   `./hooks.json` (`agy_hooks.py` → `stop_gate.py --task mutationGate`); зелёный прогон `--run-logged` на том же
   содержимом и с тем же окружением Gradle он засчитывает как свой и PIT заново не запускает. Красный `mutationGate` —
   работа роли не сделана, так и пиши.
4. Область записи — только `src/test/**` и `src/acceptanceTest/java/**` охраняемых модулей (хук роли её держит, но
   может не сработать). Ручные мутанты — только списком; продакшен-файлы не трогать даже временно, ни скриптом, ни
   патчем, ни stash. `switch`, `Map` или цепочка `if` по параметру шага, выбирающие готовые данные запроса в Java, —
   дефект `major`; каждую строку `GHERKIN LOOKUP` в логе гейта разбери. Никаких `Thread.sleep` (и коротких `get(…)` как
   доказательства ожидания): ожидание другого потока доказывают защёлки, барьеры или Awaitility с таймаутом, ассерты не
   зависят от порядка потоков.
5. **Быстрый выход при зелёном старте.** Если первый `mutationGate` чистый (0 `SURVIVED`, 0 `NO_COVERAGE`, 0
   `RUN_ERROR`) и первый `gherkinMutation` даёт `Gherkin mutation: OK` без строк `GHERKIN LOOKUP`, проверь только
   step-определения изменённых фич (каждый параметр используется, исход проверяется — правило 7) и ожидание потоков в
   изменённых тестах (защёлки или Awaitility, без `Thread.sleep`), затем итог. Ручной поиск мутантов сверх этого не нужен.
6. Итог — «Final message» роли (`gauntlet/subagents.md`, пп. 2.0, 4.5): дословные сводки `PIT summary: …`,
   `mutationGate: …` и `BUILD …` из первого и последнего прогона этого сеанса (и `Gherkin mutation: …` при правке
   step-классов), на каждый добавленный или усиленный тест — строка убитого им мутанта, выжившие мутанты с причиной.
