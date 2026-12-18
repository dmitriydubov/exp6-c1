# Установка gauntlet в этот сервис

Инструкция для Claude Code: выполняется в первой сессии по запросу «выполни gauntlet/INSTALL.md».
Цель сессии: после неё `./gradlew gauntlet` зелёный на **текущем** коде, правила ежедневной работы
`gauntlet/RULES.md` заполнены, хуки, роли и `CODEOWNERS` подключены, PR открыт. Бизнес-код и существующие тесты не
менять: всё, что найдено про старый код, идёт в отчёт. Проект с установленным набором (4.x или 5.0) — сначала раздел «Обновление набора» в конце.

Порядок важен: хуки становятся активны в момент появления `.claude/settings.json` (шаг 7) в режиме `refactor`
(`GAUNTLET_MODE=refactor`) — тогда `gauntlet/` для агентов доступен только на чтение. В ежедневном режиме хуки
выключены, файлы владельца охраняют проверки GitHub. Вся настройка делается до шага 7.

## 0. Какие сборки охраняет gauntlet
Если в корне репозитория лежит `build.gradle(.kts)` и `gradlew` — это и есть сборка, `module` остаётся
пустым. Если репозиторий — монорепо с несколькими независимыми сборками в подкаталогах (свой
`settings.gradle`, `build.gradle`, `gradlew` у каждой), gauntlet подключается к тем из них, что названы
в запросе пользователя («… для модулей core и adapter»); если не названы — остановись и
спроси, предложив кандидатов (сервисы с логикой, а не библиотеки и тестовая обвязка).
- Впиши их в `gauntlet/config/gauntlet.properties`: `module=core,adapter`. Хуки будут
  запускать Gradle в каждом изменённом модуле, CI — во всех; `src/` и `build/` — каждого модуля,
  `gauntlet/` остаётся в корне. Для сборки в корне `module` остаётся пустым: шаблон поставляется пустым,
  `core,adapter` — только пример в его комментарии. `install.sh` до любых изменений отказывается, если запись
  `module` не называет существующий каталог, и перечисляет все такие записи.
- Общие пороги — в `gauntlet/config/`; то, что у модуля своё (`basePackage`, `acceptance.glue`,
  `exclude.classes`, архитектура), — в `gauntlet/config/<module>/`: `gauntlet.properties` там дополняет
  общий файл, `architecture.properties` (и при нужде `checkstyle.xml`, allowlist'ы) заменяет общий.
  Проверить, что подхватилось: `cd <module> && ./gradlew gauntletInfo`.
- Корневую сборку **не создавай**, остальные модули не трогай. Если у модуля нет своего `gradlew`,
  скопируй `gradlew`, `gradlew.bat` и `gradle/wrapper/` из соседнего модуля.
- Если модуль зависит от библиотеки-соседа (например `shared-lib`) через артефакт из
  внутреннего Maven-репозитория, облачная сборка его не достанет: подключи соседа как
  `includeBuild('../shared-lib')` в `settings.gradle` модуля (composite build, подмена
  по group:name автоматическая) — или, если это невозможно, остановись и опиши проблему.
Шаги 1–6 выполняются для каждого модуля; пути вида `src/…`, `build.gradle` и команды `./gradlew`
относятся к каталогу модуля.

## 1. Разведка
Определи и запиши для отчёта с доказательством (файл:строка или вывод команды):
- Java приложения (`sourceCompatibility`/`targetCompatibility`/toolchain), Gradle (`gradle/wrapper/gradle-wrapper.properties`
  и `./gradlew --version`), DSL сборки (Groovy или Kotlin);
- Spring Boot и остальные фреймворки (`build.gradle(.kts)`, `gradle/libs.versions.toml`, lock-файлы и
  `./gradlew dependencies`), JUnit и другие тестовые библиотеки; не угадывай версии по эталону;
- корневой пакет сервиса (`@SpringBootApplication`) и его прямые подпакеты;
- какие подпакеты от каких зависят сейчас (импорты между ними);
- основную ветку репозитория (`git remote show origin` → HEAD branch);
- как существующие интеграционные тесты поднимают контекст (Testcontainers? какие контейнеры?);
- есть ли уже `CLAUDE.md`, `.claude/`, `.github/workflows/`;
- потолок CPU и памяти этой машины и Docker-рантайма: запусти `python3 gauntlet/hooks/host_sizing.py` и зафиксируй
  обнаруженные лимиты (`cgroup`, ОС, `docker info`), узкое место и рекомендации `conservative`/`safe` для
  `gherkin.shards` и `pit.threads`.

## 2. `gauntlet/config/gauntlet.properties` (при нескольких модулях — `gauntlet/config/<module>/gauntlet.properties`)
- `module`, `baseRef`, `cucumber.version` и пороги — только в общем файле.
- `basePackage` — корневой пакет модуля.
- `acceptance.glue` — `<basePackage>.acceptance`.
- `baseRef` — `origin/<основная ветка>`, если это не `main`.
- `project.java.version`, `project.gradle.version`, `project.framework.<имя>.version`,
  `project.test.<имя>.version` — фактические версии из шага 1, не значения шаблона. CI и роли используют
  эти записи; `./gradlew gauntletInfo` показывает их вместе с версиями инструментов.
- `gate.java.version` — major-версия JVM инструментов Gauntlet, не ниже 17: на ней работают инструменты
  набора и его ArchUnit-тест. Полную версию (`21.0.2`) Gradle читает как её major. Локальный путь задаётся только вне
  репозитория: `GAUNTLET_GATE_JAVA_HOME` или `-Pgauntlet.gateJavaHome` (JDK, не JRE); старый tracked `gate.java.home` не
  используется. Не меняй Java приложения или его toolchain. CI ставит все нужные JDK одним шагом `setup-java`;
  wrapper запускается с проектной `JAVA_HOME`, а gate JDK передаётся инструментам через
  `GAUNTLET_GATE_JAVA_HOME`. `setup-java` держит один JDK на major-версию: пиши каждую версию одинаково во всех
  сборках (`21` и `21.0.2` вместе CI отклонит), `1.8` читается как `8`. Если gate-версия пуста, CI использует `project.java.version`. В монорепо
  обе версии можно задать модулю в его оверлее: CI берёт их для каждой сборки отдельно. Минимум 17 проверяется
  и у `GAUNTLET_GATE_JAVA_HOME`: при пустой gate-версии и проекте ниже 17 CI остановится на `gauntletInfo` —
  впиши `gate.java.version` 17 или новее. Gate-версия должна быть и не ниже Java, под которую компилируется
  проект: `archTest`, приёмка и PIT загружают его классы на JVM гейта.
- `cucumber.version`, `archunit.version`, `pit.version`, `pit.junit5PluginVersion`, `jacoco.version`,
  `checkstyle.version`, `pmd.version` и плагин PIT — совместимые с обнаруженными Java/Gradle/JUnit/Spring
  версии, зафиксированные после реального прогона. Например, Boot 3.5 с JUnit 5.12 → Cucumber 7.23.0;
  Boot 4 с JUnit 6 → Cucumber 8.0.1. Это примеры, не разрешение менять зависимости проекта.
- Не обновляй JUnit, Spring Boot, Java, Gradle или другие зависимости приложения для совместимости гейтов.
  Если подходящей связки нет, остановись и вынеси владельцу варианты отдельным решением и отдельной задачей.
- `exclude.classes` — добавь маски тонких IO-адаптеров, которых достигают только интеграционные тесты
  (`*Repository`, `*Client`, `*Listener`, `*Publisher`…): их не мутируем и не считаем в CRAP.
  Не добавляй туда классы с бизнес-логикой.
- `spec.approval` оставь `chat`.
- `gherkin.shards` и `pit.threads` в `gauntlet.properties` оставь на дефолтах шаблона (`1` и `4`): мощность конкретной
  машины в git не пишется. В отчёте установки (шаг 8) покажи замер `python3 gauntlet/hooks/host_sizing.py` и предложи
  владельцу один раз сохранить локальный профиль вне git (`${XDG_CONFIG_HOME:-~/.config}/gauntlet/host.properties` на всю
  машину или `<git-common-dir>/gauntlet-hook/host.properties` для всех `git worktree` репозитория; в CI эти файлы
  игнорируются, а от записи агентом закрыты в `guard.py`; разовое переопределение — `-Pgauntlet.gherkinShards=K` и
  `-Pgauntlet.pitThreads=N`).
- `subagents.route` оставь `ask`: кто исполняет карточки сабагентов только для чтения — свои сабагенты или CLI
  другого вендора, которому уйдёт код, — решает владелец, ответом на вопрос в задаче или правкой этого ключа
  (`gauntlet/subagents.md`, раздел 5). Агент сам внешний маршрут не включает.

## 3. `gauntlet/config/architecture.properties` (при нескольких модулях — `gauntlet/config/<module>/architecture.properties`, общий файл тогда не используется)
- `base.package` — корневой пакет модуля.
- `allowed.<подпакет>=…` для **каждого** прямого подпакета — так, как зависимости устроены сейчас
  (гейт должен быть зелёным на текущем коде; незаявленный подпакет — падение с перечислением).
- `forbidden.*` оставь только те правила, которые выполняются уже сейчас; остальные закомментируй.
- В отчёт: рёбра, которые идут против направления «адаптеры → application → domain», и `forbidden`,
  которые пришлось снять. Ужесточать — решение человека, отдельными задачами.

## 4. Сборка
Kotlin DSL (`build.gradle.kts`):
```kotlin
plugins {
    // ...существующие
    id("info.solidsoft.pitest") version "1.19.0"
}
// ...
apply(from = "gauntlet/gauntlet.gradle")      // последней строкой; из модуля: "../gauntlet/gauntlet.gradle"
```
Groovy DSL (`build.gradle`):
```groovy
plugins {
    // ...существующие
    id 'info.solidsoft.pitest' version '1.19.0'
}
// ...
apply from: '../gauntlet/gauntlet.gradle'      // последней строкой; из корня: 'gauntlet/gauntlet.gradle'
```
Скрипт находит `gauntlet/` рядом с собой, а `src/` и `build/` берёт у сборки, в которой применён.
Он не меняет `./gradlew build`; все проверки идут через задачи группы `gauntlet`.

Если исходники не в UTF-8, кодировку нужно назвать явно: `options.encoding` задач `JavaCompile`. Gauntlet читает
исходники в кодировке, которую называет сборка, а без неё — как UTF-8. Сборка, которая полагается на кодировку
платформы (Windows с JDK 17 или более ранней), локально компилируется. Но гейт на ней падает с находкой E1, и так
же упадёт CI на Linux.

Если скрипт сборки задаёт историю PIT (`historyInputLocation`, `historyOutputLocation`,
`enableDefaultIncrementalAnalysis` или `withHistory` в `pitest { }` или у задачи `pitest`), убери её: с историей
PIT оставляет тесту прежние вердикты. Гейт отклоняет такую сборку, как только впервые запускает PIT; на первом
прогоне (шаг 6) мутировать нечего, и PIT не запускается.

## 5. Приёмочные тесты
В Claude Code приёмка на Gherkin в новом проекте не ставится: каждому критерию задачи пишется модульный или
интеграционный тест (`gauntlet/RULES.md`, раздел «Тесты вместо Gherkin»).
- Создай пустой каталог фич `src/acceptanceTest/resources/features/` с файлом `.gitkeep`. Шаблоны
  `gauntlet/templates/acceptanceTest/` не копируй, glue не добавляй; зависимости Cucumber объявляет конфигурация
  `acceptanceTest` набора, как в 4.x, — свои не добавляй. На таком проекте
  `acceptanceTest` пропускается (`no feature file`), `acceptanceCheck` пишет `no feature files … nothing to check`,
  `gherkinMutantsRun` пропускается (`no Examples value in scope`). Каталог не удаляй: без него `acceptanceCheck` и
  `gherkinMutants` красные — так набор отличает проект без фич от опечатки в `acceptance.features`.
- Если фичи и glue в проекте уже есть, они остаются регрессией: `acceptanceTest` гоняет их в `gauntletFast`, а
  `gherkinMutation` проверяет изменённые сценарии. Для такого проекта действуют пункты ниже.
- Step-классы (glue) живут только в `src/acceptanceTest/java`. Правку glue в другом месте (отдельный модуль, общий
  source set шагов) область `changed` не видит, и `gherkinMutation` проверит пустое множество.
- Если сборка настраивает все задачи `Test` в `doFirst` (параллель, `maxParallelForks`, `forkEvery`, провайдеры
  `-D`) и он зарегистрирован раньше строки `apply`, он не должен касаться `acceptanceTest` и `gherkinMutantsRun`:
  приёмка идёт по одному форку, мутанты — в одном JVM по одному сценарию, и набор проверяет это по потоку
  сообщений Cucumber.
- Гейты читают поток сообщений Cucumber (`cucumber.plugin` `message:`): набор добавляет его к плагинам проекта
  из `systemProperty 'cucumber.plugin'` задачи (туда же Gradle кладёт `-D` из `jvmArgs`) или из
  `junit-platform.properties`. Свои плагины Cucumber задавай там, а не провайдером аргументов: его `-D` набор
  перекрывает, и плагин пропадает. Cucumber 8 пишет поток только с
  Jackson: набор добавляет `tools.jackson.core:jackson-databind` без версии в свои зависимости приёмки по
  умолчанию (версию задаёт BOM или dependency-management проекта). Если сборка сама создаёт source set
  `acceptanceTest` или его зависимости раньше строки `apply`, добавь Jackson сам:
  `acceptanceTestRuntimeOnly 'tools.jackson.core:jackson-databind'` или Jackson 2 —
  `com.fasterxml.jackson.core:jackson-databind` вместе с `com.fasterxml.jackson.datatype:jackson-datatype-jdk8`.
- Если контексту приёмки нужны PostgreSQL, RabbitMQ и т. п., Testcontainers подключаются в её
  `CucumberSpringConfiguration` так же, как в существующих интеграционных тестах (`@ServiceConnection` /
  `@DynamicPropertySource`). На полном прогоне
  `gherkinMutation` сценарии выполняются тысячами подряд в одном JVM, поэтому держи `@Before`/`@After` быстрыми:
  очищай только непустые таблицы (проверкой `EXISTS` перед `TRUNCATE`), восстановление отказов стенда (пауза контейнера,
  сброс блокировки лидера, повторная подписка слушателей брокера) запускай в `@After` только если в сценарии реально
  вызывался шаг инжекции отказа (снимая флаг отказа лишь после полной переподписки слушателей), а тестовые очереди
  RabbitMQ дренируй циклом `basicGet` вместо `channel.queuePurge` (тысячи `queue.purge` на классической очереди
  RabbitMQ 4.1 копят `/` в пути сегмента индекса до `{error,enametoolong}`).

## 6. Первый прогон
`./gradlew gauntlet --continue` (из каталога сборки). Изменённых main-классов в этой ветке нет, поэтому Checkstyle, CRAP,
DRY, PIT и Gherkin-мутация проверят пустое множество; реально прогоняются `integrityCheck`, `test`,
`archTest` и `testCensus`. Чини только конфигурацию gauntlet:
- `integrityCheck` нашёл в старых тестах `@Disabled`, `assume*`, `disabledWithoutDocker` и т. п., а в скрипте
  сборки — фильтр тестов (`test { exclude '**/*IT*' }`, `useJUnitPlatform { excludeTags … }`) →
  запиши каждое в `gauntlet/config/integrity-allowlist.txt` с причиной `pre-existing at install`
  и перечисли в отчёте. Сами тесты и скрипт сборки не трогай.
- `testCensus` нашёл `INTEGRITY T6 <путь>:<метод>  T6  # test: not in its test plan` — тестовый метод, который задача
  скомпилировала, но не запустила. Типичные причины: давний фильтр в скрипте сборки (`test { exclude '**/*IT*' }`
  при задаче `integrationTest`, `useJUnitPlatform { excludeTags … }`) или тестовой платформы, TestNG
  `@Test(enabled = false)`, тесты JUnit 4 без движка vintage (они не запускались никогда; движок не добавляй —
  зависимости при установке не меняются), `@TestFactory` без динамических тестов. Запиши каждое в
  `gauntlet/config/integrity-allowlist.txt` (или `gauntlet/config/<module>/`) строкой
  `<glob пути исходника>[:<метод>] T6 # pre-existing at install: <почему>`: один glob на фильтр, когда имена это позволяют
  (`src/test/java/**/*IT.java T6`), иначе строку на файл класса. Строку B2 для самого фильтра в скрипте оставь, как
  раньше. Перечисли в отчёте; тесты и скрипт сборки не трогай. Так же `acceptanceCheck` называет фичу, сценарии
  которой отфильтрованы (`ACCEPTANCE F2 <путь>  X of Y scenario(s) ran`): строка `<glob пути фичи> F2 # …`.
- `testCensus` нашёл `INTEGRITY T7 …` — тест или класс пропущен (`@Disabled`, условие, `assume*`, Testcontainers без
  Docker) или прерван, `INTEGRITY T8 …` — упал при `ignoreFailures`. Запиши строкой
  `<glob пути исходника> T7 # pre-existing at install: <почему>` (T8 — так же) рядом со строкой T1–T5 или B1 того же
  места: законный пропуск принимают две строки. Перечисли в отчёте.
- `archTest` перечислил незаявленные подпакеты или рёбра → шаг 3.
- `test` красный → это не про gauntlet. Если причина в окружении (нужен Docker: в облачной VM
  `service docker start` падает на ulimit — запусти `nohup dockerd --host=unix:///var/run/docker.sock &` и
  дождись `docker info`) — подними окружение; если тест падает по существу — в отчёт, не чини.
- `gauntletScope` не находит merge-base → `git fetch origin +refs/heads/<ветка>:refs/remotes/origin/<ветка>`
  (именно с refspec: клон облачной сессии может быть single-branch, и обычный `git fetch origin main`
  не создаст `origin/main`); если клон shallow — сначала `git fetch --unshallow origin`.
Повторяй до зелёного. В отчёт выпиши фактически проверенную матрицу `project.*`, `gate.java.*` и версий
инструментов. Просмотри diff манифестов сборки: там только подключение Gauntlet, никаких обновлений версий
приложения или его зависимостей. Такое обновление прекращает установку и уходит владельцу отдельным решением.

**Базовый список старого долга рисков.** На существующем коде полный прогон (`scope=all`) проверит все триггеры
рисков и пробы старого кода. Чтобы зафиксировать старый долг в базовом списке до первого PR, выполни в каталоге
каждой охраняемой сборки `./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue`, затем из корня репозитория
`python3 gauntlet/tools/risk_map.py --baseline` (в монорепо для каждого модуля:
`python3 gauntlet/tools/risk_map.py --baseline --module <модуль>`). Список пишется в
`gauntlet/config/risk-baseline.txt` (для модуля — `gauntlet/config/<модуль>/risk-baseline.txt`): это **файл
владельца**, он коммитится в PR установки (проверить число записей: `./gradlew gauntletInfo`). Перед `--baseline`
прочитай вывод `riskProbes`: строка `riskProbes: the probe test failed before the probe` значит, что тест пробы не
поднял контекст (профиль, база, Testcontainers). Задай `risk.probe.base` в `gauntlet/config/risks.properties` — базовый
класс или аннотацию тестов проекта — или, по решению владельца, `risk.probes=off` с `risk.probes.reason` и повтори
прогон. Без отчёта `riskProbes` того же прогона Gradle `risk_map.py --baseline` отказывает с этой подсказкой.

## 7. Правила, документы и подключение — последним
**Правила ежедневной работы.** Заполни места шаблона `gauntlet/RULES.md` фактами проекта: раздел «Проект» — 2–4 строки о
сервисе, модули, документы; раздел «Жёсткие правила», правило 5 — значения лимитов из `gauntlet/config/checkstyle.xml`,
`pmd-ruleset.xml` и `gauntlet.properties`. Остальной текст не меняй; файл не длиннее 6 000 символов
(`python3 gauntlet/tools/prose_check.py gauntlet/RULES.md`).

**Новый проект** (кода сервиса ещё нет или он не описан): `README.md` (пакеты, соглашения, HTTP API),
`docs/operations.md` (запуск, переменные окружения, контур), каркас пакетов по `architecture.properties`. Приёмка на
Gherkin не ставится (шаг 5).

**Подключение.** Обнови строки `gauntlet/SOURCES.md` под фактические версии стека из шага 1 (и приложи предметные источники в раздел
«Предметная область» `gauntlet/PROCESS.md`). Сначала `python3 gauntlet/hooks/selftest.py` — самопроверка хуков на этой VM, ожидается `0 failed`.
Затем `GAUNTLET_CODEOWNER=@<владелец> bash gauntlet/install.sh` (`@user` или `@org/team` из запроса владельца; не
назван — спроси). Скрипт создаст `.claude/settings.json` (включая `SubagentStop` для `hardener` и
`report_check.py --hook` на `PreToolUse` `SubagentHandback` и `SubagentStop` для `checker`), `.claude/agents/` (роли specifier,
hardener, reviewer и `checker` — она исполняет карточки сабагентов только для чтения),
`.github/workflows/gauntlet.yml`, `.github/workflows/gauntlet-kit.yml`, `.github/CODEOWNERS` из
`gauntlet/templates/CODEOWNERS` (владелец путей набора и агентов; если `CODEOWNERS` уже есть в `.github/`, в корне
или в `docs/` — рядом с ним `CODEOWNERS.gauntlet.new`: слей строки в существующий файл и удали копию) и добавит
`@gauntlet/RULES.md` первой строкой корневого `CLAUDE.md` — вне любого блока кода (строку `@gauntlet/CLAUDE.md` набора 4.x
заменит на месте, действующий импорт вне блоков кода и фрагментов в обратных кавычках не повторит); существующие роли/workflow не перезаписывает: при отличиях создаёт `*.gauntlet.new`;
просмотри новую штатную версию, слей её с пользовательскими правками и удали сгенерированную копию; проектные
ограничения ролей вместо правки штатных ролей — в `gauntlet/config/role-policy.md`, его роли читают сами и он только
ужесточает правила набора; публичные репозитории в облаке для сборки, которая читает только `publicRepositories`, —
`remote.publicRepositories=true` в `gauntlet.properties`, без форка хуков; `gauntlet/REFERENCE.md`, разделы 1 и 2). Если
`settings.json` уже содержит хук набора дважды, остаётся первый; хуки пользователя не трогаются. До любых
изменений скрипт отказывается и называет причину:
- символическая ссылка на месте `.claude`, `.claude/settings.json` или `.claude/agents` (guard охраняет
  настоящий путь, и файл по ссылке агенты могли бы менять) — замени ссылку настоящим файлом или каталогом;
- `settings.json`, который не объект, каталог или запись в нём не того типа (`hooks`, событие, группа, хук,
  `command`, `permissions`, `allow`/`deny`) — сообщение называет запись, исправь её.
После этого шага `gauntlet/`, `.claude/`, `CLAUDE.md`, `CODEOWNERS` и файлы других агентных инструментов
(`AGENTS.md`, `.codex/`, `.gemini/`, `.agents/`, `.grok/`, `.kimi-code/`, `.qwen/`, `.mcp.json` и др.,
`gauntlet/README.md`, раздел 5) не редактируй: в режиме `refactor` их охраняет guard, в ежедневном —
`gauntlet kit unchanged` и `CODEOWNERS`.

**Облачные среды** (настраивает владелец, в отчёт — что настроить): основная — без `GAUNTLET_MODE` (ежедневный
режим) и `<repo> refactor` — с `GAUNTLET_MODE=refactor` (`gauntlet/REFACTOR.md`). В обеих —
`ORG_GRADLE_PROJECT_publicRepositories=true`, если сборка читает это свойство (`gauntlet/REFERENCE.md`, раздел 1).

## 8. Коммит, push, PR
`git add -A && git commit -m "chore: install the gauntlet"`, `git push -u origin HEAD`, затем
`gh pr create` с отчётом:
- модуль (если монорепо) и как подключены соседние библиотеки;
- обнаруженные версии проекта (`project.*`), отдельная JVM гейта (`gate.java.*`), совместимые версии
  инструментов и доказательство их реального прогона; заполненные `basePackage`/`glue`/`baseRef`;
- `exclude.classes` и почему;
- архитектура: заявленные компоненты, рёбра против направления, снятые `forbidden`;
- integrity-исключения с причинами;
- файлы других агентных инструментов, которые уже есть в проекте: после merge их меняет только человек, а PR,
  который их меняет, красный на `gauntlet kit unchanged`;
- замер ресурсов этой машины (`python3 gauntlet/hooks/host_sizing.py`) и однократный вопрос владельцу, сохранять ли
  рекомендованный профиль `gherkin.shards`/`pit.threads` вне git (`${XDG_CONFIG_HOME:-~/.config}/gauntlet/host.properties`
  или `<git-common-dir>/gauntlet-hook/host.properties`);
- облачные среды для владельца: основная и `<repo> refactor`, их переменные окружения;
- защита основной ветки для владельца (`gauntlet/README.md`, раздел 5): обязательные проверки `gauntlet` и
  `gauntlet kit unchanged` с источником GitHub Actions, «Require review from Code Owners», без прямых push;
  владелец `CODEOWNERS` и слияние `CODEOWNERS.gauntlet.new`, если он создан. Защита веток есть у публичного
  репозитория на любом тарифе, у приватного — на GitHub Pro, Team и Enterprise. На GitHub Free у приватного
  репозитория `GET repos/<owner>/<repo>/branches/main/protection` и `.../rulesets` отвечают 403 «Upgrade to GitHub Pro
  or make this repository public»: мерж не блокируется, и код-владельцы не работают вовсе — у приватного репозитория
  они есть с GitHub Pro (GitHub Docs, «About code owners»), `CODEOWNERS` ревьюера не назначает. Владелец сам смотрит
  PR и перед мержем — `python3 gauntlet/tools/ci_status.py --pr <номер>` (итог `passed`);
- что не удалось прогнать и почему.

Человек прочитает отчёт и смержит PR — это и есть утверждение установки. После merge он делает обязательными
проверки `gauntlet` и `gauntlet kit unchanged` с источником GitHub Actions и включает «Require review from Code
Owners» (`gauntlet/README.md`, раздел 5).
PR установки проверки `gauntlet kit unchanged` не показывает: в основной ветке ещё нет её workflow. Каждый
следующий PR обновления набора на ней красный — так задумано: человек читает список файлов и мержит сам.

**Политика Actions для публичного репозитория.** В публичном репозитории GitHub по умолчанию блокирует запуск workflow
по событию `pull_request_target` (принудительно с 2026-12-02): без своей политики прогон `gauntlet kit` падает со
`startup_failure`, и обязательная проверка `gauntlet kit unchanged` не появляется на PR. В приватных и внутренних
репозиториях эта политика не действует. Переводить `.github/workflows/gauntlet-kit.yml` на `pull_request` нельзя: PR
смог бы отключить проверку правкой файла; сам `gauntlet-kit.yml` код PR не запускает. Владелец разрешает запуск одним
из двух способов:
- в интерфейсе GitHub: **Settings → Actions → Policies** → активная политика с областью
  `.github/workflows/gauntlet-kit.yml` и правилом событий (`restrict_action_events`), разрешающим
  `pull_request_target`;
- или командой REST:
  ```bash
  gh api --method POST \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2026-03-10" \
    repos/<owner>/<repo>/actions/policies \
    --input - <<'JSON'
  {
    "name": "gauntlet kit pull_request_target",
    "enforcement": "active",
    "conditions": {
      "workflow_path": {
        "include": [".github/workflows/gauntlet-kit.yml"],
        "exclude": []
      }
    },
    "rules": [
      {
        "type": "restrict_action_events",
        "parameters": {
          "allowed_events": ["pull_request_target"]
        }
      }
    ]
  }
  JSON
  ```

## Обновление набора
На проекте с набором 4.x хуки 4.22 вызывают guard напрямую: до перевода хуков на проверку режима он отказывает
любой записи в `gauntlet/`, `.claude/` и `CLAUDE.md`, в том числе сессии этой инструкции.
- **Шаг 0 — владелец.** Файлы набора не заменяются распаковкой бандла поверх проекта: она затёрла бы
  `.claude/settings.json`, корневой `CLAUDE.md` и проектные правки файлов набора. В ветке обновления:
  1. Распакуй во временные каталоги вне репозитория новый бандл (`<tmp>/new`) и бандл установленной ревизии
     (`<tmp>/old`) — `gauntlet-kit-bundle.md` из `gauntlet-developer` на коммите этой ревизии; для 4.x её называет PR
     прежней установки. Набор 5.0 и новее записал ревизию и SHA-256 своего бандла в `.claude/.gauntlet-manifest.json`:
     тогда вместо `--old <tmp>/old` дай `--kit-repo <клон gauntlet-developer>`, и скрипт найдёт бандл в его истории
     сам. Распаковщик и `chmod` — по шапке бандла.
  2. `python3 <tmp>/new/gauntlet/tools/kit_update.py --stage <tmp>/stage --old <tmp>/old --new <tmp>/new --project .`
     готовит обновление в `<tmp>/stage` и ничего не меняет в проекте: роли, настройки и workflow — в
     `gauntlet/claude/` и `gauntlet/ci/`; роли и workflow проекта сверяются с прежним бандлом так же, как файлы
     `gauntlet/` (штатные `install.sh` заменит на месте, изменённые проектом сливаются; `--apply` записывает их версию в
     `.claude/.gauntlet-manifest.json`, и `*.gauntlet.new` не появляется); файл `gauntlet/`, равный файлу прежнего
     бандла, заменяется, изменённый
     проектом — сливается трёхсторонне (строки, где набор только переименовал `gauntlet/CLAUDE.md` в
     `gauntlet/PROCESS.md`, конфликта не дают); оверлеи `gauntlet/config/<module>/` и существующий `gauntlet/RULES.md`
     не пишутся. Конфликт скрипт кладёт в каталог этапа с маркерами git и называет файлы и следующую команду. Файлы,
     которых нет в новом бандле, он перечисляет, а не удаляет.
  3. Разреши маркеры в файлах `<tmp>/stage/files/…`, затем `python3 <tmp>/new/gauntlet/tools/kit_update.py --apply
     <tmp>/stage --project .`: перенос в проект; пока маркер остался или файл проекта изменился после `--stage` —
     отказ без изменений.
  4. Если `--stage` назвал раздел шаблона новой ревизии, которого нет в существующем `gauntlet/RULES.md` (при
     обновлении с 5.0 — «Классы риска»), перенеси в файл этот раздел и названные строки других разделов из
     `<tmp>/new/gauntlet/RULES.md`, сохранив проектные правила.
  5. `GAUNTLET_BUNDLE=<новый бандл> GAUNTLET_CODEOWNER=@<владелец> bash gauntlet/install.sh` (`GAUNTLET_BUNDLE` —
     запись ревизии для следующего обновления) из терминала или из сессии облачной среды с
     `GAUNTLET_GUARD=off` и `GAUNTLET_STOP_HOOK=off`. Скрипт заменяет хуки 4.x командами за проверкой режима без
     второй копии, сохраняя хуки пользователя, строку `@gauntlet/CLAUDE.md` корневого `CLAUDE.md` — строкой
     `@gauntlet/RULES.md` (остальные строки файла не меняются), ставит `CODEOWNERS` (шаг 7) с проектными путями
     `HUMAN_OWNED` из `gauntlet/hooks/guard.py`, которых нет в шаблоне, и называет их.
  6. При обновлении до 5.1+, если базовый список старого долга `gauntlet/config/risk-baseline.txt` (в монорепо —
     `gauntlet/config/<модуль>/risk-baseline.txt`) пуст (`kit_update.py --apply` печатает этот шаг), выполни в
     каталоге сборки `./gradlew riskCensus riskProbes -Pgauntlet.scope=all --continue`, затем из корня
     `python3 gauntlet/tools/risk_map.py --baseline` (для модуля — `--module <модуль>`). Список — **файл владельца**,
     включи его в коммит PR обновления (число записей показывает `./gradlew gauntletInfo`). Строка
     `riskProbes: the probe test failed before the probe` в выводе — задай `risk.probe.base` по тестам проекта или, по
     решению владельца, `risk.probes=off` с `risk.probes.reason` и повтори прогон: без отчёта `riskProbes` того же
     прогона `--baseline` отказывает.
  7. Закоммить и запушь.
- Дальше — после шага 0, в сессии `daily` (среда без `GAUNTLET_MODE`) по запросу «выполни gauntlet/INSTALL.md»:
  проектные части прежнего `gauntlet/CLAUDE.md` — описание репозитория, таблица источников предметной области, проектные
  правки правил — перенеси в `gauntlet/RULES.md` (разделы «Проект» и «Жёсткие правила»; шаг 7); прежний текст —
  `git show <коммит до обновления>:gauntlet/CLAUDE.md`. Затем удали прежний `gauntlet/CLAUDE.md`: в 5.0 файл процесса —
  `gauntlet/PROCESS.md` (по нему работают режим `refactor` и адаптер Antigravity; `kit_update.py` слил в него проектные
  правки прежнего файла). С адаптером Antigravity корневые `GEMINI.md` (короткий для `daily`, ≤ 8 000 байт) и
  `.agents/` скопируй из `gauntlet/adapters/antigravity/project/` заново (шаг печатает и `install.sh`, сам он их не
  копирует) и проверь `python3 gauntlet/adapters/antigravity/agy_hooks.py verify` — проверяет шаблоны и хуки обоих
  режимов (`daily` и `refactor`; ссылки на полный процесс ведут на `gauntlet/adapters/antigravity/refactor.md` и
  `gauntlet/PROCESS.md`).
- `CLAUDE.md` модулей не меняются. `kit_update.py --stage` под каждым файлом прежнего набора, которого нет в новом,
  печатает файлы проекта вне `gauntlet/` со ссылками на него (`referred to in …`): поправь их или удали в коммите
  обновления.
- При переходе с 4.x удали замороженную обвязку других агентных инструментов: корневой `AGENTS.md`, `.codex/`, `.grok/`
  и `gauntlet/adapters/{codex,grok,kimi,qwen}/`. Она читает удалённый `gauntlet/CLAUDE.md`, а agy вместе с `GEMINI.md`
  загружает и корневой `AGENTS.md` с процессом 4.x.
- Существующие фичи и glue остаются регрессией (шаг 5): `acceptanceTest` гоняет их в `gauntletFast`.
- Облачные среды и защита основной ветки — как в шагах 7 и 8.
- Для публичного репозитория проверь политику Actions из шага 8 для `.github/workflows/gauntlet-kit.yml`
  (разрешение `pull_request_target` в Settings → Actions → Policies или REST): без неё `gauntlet kit` завершается со
  `startup_failure` и проверка `gauntlet kit unchanged` не появляется на PR.
- PR обновления меняет файлы набора и красный на `gauntlet kit unchanged` — так задумано: мержит владелец, при защите
  ветки — обходом администратора.
