# Карточка задачи: оплата счёта через внешний платёжный шлюз

Первое сообщение сессии исполнителя — Claude Code или `agy` (режим `daily`).

## Задача

Счёт оплачивается через внешний платёжный шлюз вместо мгновенной отметки `PAID`: платёж по ключу идемпотентности на
полный `total` счёта, вызов шлюза вне транзакции БД с таймаутами и повторами, итог — из ответа шлюза, подписанного HMAC
вебхука или сверки зависших операций по расписанию. Оплата счёта доходит до других сервисов событием `INVOICE_PAID`
через outbox, не больше одного раза на счёт; отказ и возврат — событиями `PAYMENT_FAILED` и `PAYMENT_REFUNDED`.
Добавляется частичный возврат платежа, который и под параллельными запросами не превышает сумму платежа. Ручная оплата
и аннулирование счёта запрещены, пока у счёта есть платёж в обработке; схема БД переходит на версионные миграции Flyway.

## Задача для Jira и оценка

- Заголовок: Оплата счёта через платёжный шлюз: платёж, вебхук, outbox, частичный возврат, сверка, миграции Flyway.
- Описание: Платёж `POST /api/invoices/{invoiceId}/payments` с ключом идемпотентности: запись `PENDING`, вызов шлюза
  вне транзакции с таймаутами и повторами с отступом, итог `SUCCEEDED`, `FAILED` или `PENDING`; чтение платежей.
  Вебхук `POST /api/payment-gateway/webhooks` с подписью HMAC-SHA256 по сырому телу, окном времени и дедупликацией по
  `eventId`. События `INVOICE_PAID`, `PAYMENT_FAILED`, `PAYMENT_REFUNDED` в таблице `outbox_events` с фоновой
  публикацией. Частичный возврат `POST /api/payments/{paymentId}/refunds`, сверка зависших платежей и возвратов по
  расписанию и через `POST /api/payments/reconcile`. Запрет ручных `pay` и `void` при платеже в обработке; схема — на
  миграциях Flyway.
- Оценка: 64 ч (8 рабочих дней) — 7 новых эндпоинтов и правка двух старых, 4 новые таблицы и перевод схемы на Flyway,
  HTTP-клиент с таймаутами и повторами, проверка подписи, две фоновые задачи, 43 критерия с отдельными тестами,
  параллельные и откатные интеграционные тесты с заглушкой шлюза; ориентир — задача кредитного баланса того же сервиса
  (5 эндпоинтов, 38 критериев, 40 ч).

## Контекст и карта кода

Версии из сборки (`./gradlew dependencies`): Java 21 (toolchain), Spring Boot 4.0.7, Spring Framework 7.0.8,
Jackson 3.1.4, H2 2.4.240 (`MODE=PostgreSQL`), HikariCP 7.0.2, Tomcat 11.0.22, JUnit 6.0.3, Mockito 5.20.0,
AssertJ 3.27.7, Awaitility 4.3.0. Новая зависимость одна — `org.springframework.boot:spring-boot-starter-flyway` без
версии (BOM Spring Boot 4.0.7: Flyway 11.14.1). Пути ниже — от `src/main/java/com/example/billing/`, если не указано
иное.

| Что | Где | Роль в задаче |
|---|---|---|
| Схема БД | `src/main/resources/schema.sql` | перенести `git mv` в `src/main/resources/db/migration/V1__baseline.sql` без правки содержимого |
| Новые таблицы | `src/main/resources/db/migration/V2__payments.sql` | создать: `payments`, `refunds`, `outbox_events`, `payment_gateway_events` и индексы (решение 2) |
| Настройки | `src/main/resources/application.properties` | менять: `spring.sql.init.mode=never`, свойства шлюза, сверки и публикации (решение 11) |
| Сборка | `build.gradle` | менять: одна строка `implementation 'org.springframework.boot:spring-boot-starter-flyway'` |
| `InvoiceService.pay`, `voidInvoice`, `requireOpenInvoice` | `application/InvoiceService.java:84`, `:94`, `:127` | менять: блокировка строки счёта, `409 PAYMENT_IN_PROGRESS` при платеже `PENDING` |
| `InvoiceRepository`, `JdbcInvoiceRepository` | `application/InvoiceRepository.java`, `adapter/persistence/JdbcInvoiceRepository.java:75` | дополнить: чтение счёта с блокировкой (`SELECT … FOR UPDATE`), условная смена статуса |
| Счёт и его оплата | `domain/Invoice.java`, `domain/InvoiceCalculator.java#markPaid` | читать: перевод в `PAID` с `paidAt` |
| Отказы | `application/BillingException.java`, `adapter/web/ApiExceptionHandler.java` | дополнить: вид отказа `401`; `409` на временные ошибки БД (решение 12) |
| Проверка входа | `application/InputValidator.java#requireKey`, `application/ScalarValidator.java#requireInstant` | использовать: ключи, идентификаторы, `occurredAt`; новая проверка суммы возврата (решение 13) |
| Деньги | `domain/Money.java` | использовать; `Money.parse` не менять |
| Аудит | `application/AuditService.java#append` | использовать: события платежа и счёта |
| Платёж, возврат, события | новые классы в `domain/` и `application/` | создать: модели, статусы, сервисы, шаги записи, порты (хранилища, шлюз, публикация, ожидание) |
| Клиент шлюза | новый пакет `adapter/gateway/` | создать: `RestClient`, запросы и ответы шлюза (решение 6) |
| HTTP | новые контроллеры в `adapter/web/` | создать по образцу `UsageController`: платежи, возвраты, сверка, вебхук; запросы и представления — отдельными файлами |
| Хранилища | новые классы в `adapter/persistence/` | создать по образцу `JdbcUsageRepository` |
| Фоновые задачи и публикация | новые адаптеры (например `adapter/scheduling/`, `adapter/outbox/`) | создать: задача сверки, задача публикации, адаптер публикации в лог |
| Конфигурация | новый класс в `config/`; `config/PersistenceConfiguration.java` | создать: бины, свойства, `@EnableScheduling`; бины `Clock` и `IdGenerator` не менять |
| Тестовый стенд | `src/test/java/com/example/billing/application/BillingTestFixture.java` | дополнить порты в памяти (или отдельный стенд платежей рядом) |
| HTTP-тест | `src/test/java/com/example/billing/adapter/web/BillingApiTest.java` | читать: образец интеграционного теста, регрессия |
| Очистка приёмки | `src/acceptanceTest/java/com/example/billing/acceptance/AcceptanceStateHook.java` | если каталог есть — менять: удалять строки новых таблиц до `invoices`; `flyway_schema_history` не трогать |
| Сценарий | `src/acceptanceTest/resources/features/billing_lifecycle.feature` | если есть — читать: регрессия |
| Документы | `README.md`, `docs/operations.md` | менять (AC-43) |

Образцы, которым следовать: `application/UsageService.java` — идемпотентная запись: поиск по ключу, сверка параметров
повтора, `insertIfAbsent` и повторное чтение, выбор `201` или `200`; `adapter/web/UsageController.java` — контроллер
подресурса и код ответа по результату; `application/SubscriptionService.java#saveTransition` с
`adapter/persistence/JdbcSubscriptionRepository.java#update` — условное обновление, которое возвращает `false`;
`domain/InvoiceCalculator.java` — чистые функции, возвращающие новые записи; `application/ScalarValidator.java` — отказ
`BillingException.invalid(<поле>)`; `BillingTestFixture` с `UsageServiceTest` — модульные тесты на портах в памяти и
имитация гонки; `adapter/web/BillingApiTest.java` — HTTP-тест с `@Tag("no-mutate")`, `RANDOM_PORT` и уникальными кодами.

Технические решения, принятые при подготовке карточки:

1. Сборка и миграции. В `build.gradle` — одна строка `implementation 'org.springframework.boot:spring-boot-starter-flyway'`
   без версии: в Spring Boot 4 автоконфигурация Flyway лежит в модуле `spring-boot-flyway`, который приходит со
   стартером, одного `flyway-core` мало. Flyway 11.14.1 поддерживает H2 без отдельного модуля. `schema.sql` переносится
   `git mv` в `src/main/resources/db/migration/V1__baseline.sql` без единого изменённого байта: правка меняет контрольную
   сумму миграции, а карта рисков видит строки `V1` новыми. Новые таблицы и индексы — `V2__payments.sql`.
   `spring.sql.init.mode=never`. После старта в `flyway_schema_history` — строки версий `1` и `2` с `success = TRUE` и
   служебная строка Flyway без версии (`installed_rank = -1`, тип `TABLE`); версии проверяются с `WHERE version IS NOT NULL`.
2. Таблицы `V2__payments.sql`. Деньги — `NUMERIC(14, 2)`, моменты — `TIMESTAMP WITH TIME ZONE`, порядок создания —
   `seq BIGINT GENERATED BY DEFAULT AS IDENTITY UNIQUE`, как у `audit_events`. Списки и отборы сортируются по `seq`:
   часы теста стоят на месте, и `created_at` у записей совпадает.
   - `payments`: `id VARCHAR(64)` (ключ), `seq`, `invoice_id` → `invoices`, `account_id` → `accounts`,
     `idempotency_key VARCHAR(64)`, `amount`, `refunded_amount`, `status VARCHAR(32)`, `charge_id VARCHAR(200)`,
     `failure_reason VARCHAR(255)`, `attempts INTEGER`, `created_at`, `updated_at`; `UNIQUE (invoice_id, idempotency_key)`;
     индекс `(status, created_at)`.
   - `refunds`: `id`, `seq`, `payment_id` → `payments`, `idempotency_key`, `amount`, `status`,
     `gateway_refund_id VARCHAR(200)`, `failure_reason VARCHAR(255)`, `created_at`, `updated_at`;
     `UNIQUE (payment_id, idempotency_key)`; индекс `(status, created_at)`.
   - `outbox_events` — ровно по таблице ТЗ; индекс `(published_at, seq)`.
   - `payment_gateway_events` — принятые события вебхука: `event_id VARCHAR(200)` (ключ), `event_type VARCHAR(32)`,
     `merchant_reference VARCHAR(200)`, `charge_id VARCHAR(200)`, `occurred_at`, `received_at`.
3. Транзакции. Ни один вызов шлюза не идёт внутри транзакции БД. Оркестратор платежа, возврата и сверки транзакцию не
   открывает: шаг «записать `PENDING`» → вызовы шлюза с повторами → шаг «записать итог». Шаг записи — метод с
   `@Transactional` отдельного бина: в режиме прокси вызов `@Transactional`-метода своего же класса транзакцию не
   открывает. Транзакция откатывается на `RuntimeException`.
4. Конкурентность. Первый шаг каждой транзакции, которая меняет счёт или решает судьбу его платежа, — блокировка строки
   счёта `SELECT … FROM invoices WHERE id = :id FOR UPDATE`: создание платежа, ручные `pay` и `void`, запись итога
   платежа (ответ шлюза, вебхук, сверка). Первый шаг создания возврата и записи итога возврата — блокировка строки
   платежа. Где нужны обе строки, счёт блокируется раньше платежа. Переход из `PENDING` — условный
   `UPDATE … WHERE id = :id AND status = 'PENDING'` (`JdbcClient` возвращает число строк); 0 строк — запись уже закрыл
   другой путь, шаг больше ничего не пишет (ни счёта, ни outbox, ни аудита) и возвращает текущее состояние. Счёт в
   `PAID` — `UPDATE … WHERE id = :id AND status = 'OPEN'`. Поведение H2 2.4.240 при уровне изоляции по умолчанию
   READ COMMITTED: `UPDATE` и `SELECT … FOR UPDATE` ждут чужую блокировку строки и перепроверяют условие на
   зафиксированной версии; вставка ключа, совпавшего с незафиксированной строкой другой транзакции, ждёт конца той
   транзакции — после фиксации `DuplicateKeyException` (23505), после отката вставка проходит; ожидание дольше таймаута
   блокировки (2000 мс) — ошибка 50200, в Spring — `QueryTimeoutException`. Поэтому транзакции короткие и без вызовов
   шлюза.
5. Вебхук. Контроллер берёт тело как `byte[]` с `@RequestBody(required = false)` (нет тела — пустой массив) и заголовок
   `Gateway-Signature` строкой, без ограничения `consumes`: `401` приходит раньше любого разбора. Заголовок — ровно
   `t=<1–18 цифр>,v1=<1–128 символов без запятой и пробела>`, иначе `INVALID_SIGNATURE` / `Gateway-Signature`.
   Давность — модуль `Duration` между `t` секундами Unix и `clock.instant()`, без перевода `t` в `Instant`
   (`t` = 999999999999999999 даёт `STALE_SIGNATURE`, а не 500). Ожидаемая подпись — HMAC-SHA256
   (`Mac.getInstance("HmacSHA256")`, ключ — байты UTF-8 секрета) по байтам текста `t` из заголовка, точки и сырого тела,
   шестнадцатеричная в нижнем регистре (`HexFormat.of()`); сравнение с `v1` — `MessageDigest.isEqual` по байтам UTF-8.
   Тело разбирается Jackson после проверки подписи, неизвестные поля не мешают. Поля: `eventId`, `chargeId`,
   `merchantReference` — после trim от 1 до 200 символов; `type` — `charge.succeeded` или `charge.declined`;
   `occurredAt` — `ScalarValidator.requireInstant`; `declineCode` — `null` или до 200 символов; пустая строка — нет поля;
   порядок проверки — как перечислено; тело не JSON-объект — `body`.
   Обработка — одна транзакция. Первый шаг — вставка события в `payment_gateway_events`; ключ занят (в том числе
   параллельной доставкой, после ожидания её фиксации) — `DUPLICATE`, ничего не меняется. Затем платёж по
   `merchantReference`: нет — `UNKNOWN_PAYMENT`; есть — блокировка строки его счёта, платёж перечитывается: не `PENDING`
   — `ALREADY_FINAL`; иначе — переход по решению 4 и `APPLIED`. Принятым считается любое событие, прошедшее подпись и
   разбор тела: повторная доставка события с исходом `UNKNOWN_PAYMENT` или `ALREADY_FINAL` тоже даёт `DUPLICATE`.
   Событие с ответом `401` или `400` не сохраняется.
6. Клиент шлюза. Порт шлюза — в `application`, реализация — в адаптере на `RestClient` (spring-web 7.0.8): базовый адрес
   — `billing.gateway.base-url`, фабрика запросов `JdkClientHttpRequestFactory` поверх `HttpClient` с
   `connectTimeout(connect-timeout)` и `setReadTimeout(read-timeout)`. Ответ разбирается в `exchange(...)`: обработчики
   статусов `retrieve()` (исключения на 4xx и 5xx) не участвуют. Таймаут, отказ и обрыв соединения приходят как
   `ResourceAccessException`. Ответ списания и возврата: `201` с разобранным телом и известным статусом — итог; `400`,
   `409`, `422` — отказ без повторов; `429`, `5xx`, `ResourceAccessException` — временная ошибка; любой другой код,
   тело, которое не разбирается, неизвестный `status`, пустой или длиннее 200 символов `chargeId` или `refundId`,
   `declineCode` длиннее 200 символов — тоже временная ошибка: платёж и возврат не закрываются без явного ответа шлюза.
   Запрос статуса в сверке — один вызов за прогон без повторов (следующий прогон и есть повтор): `200` с разобранным
   телом — итог, `404` — «не создавалось», остальное — без изменений.
7. Повторы. На одно списание и один возврат — не больше `max-attempts` вызовов; повтор — только после временной ошибки;
   пауза перед `n+1`-м вызовом — `initial-backoff × 2^(n−1)`. Пауза — через порт ожидания (в эксплуатации
   `Thread.sleep(Duration)`), не через `Clock`: часы теста стоят, и ожидание по ним не кончится; модульный тест
   подменяет порт записью длительностей. Прерванная пауза восстанавливает флаг прерывания и прекращает повторы, исход
   неизвестен (`PENDING`). `attempts` сохраняется вместе с итогом вызовов: пока идёт первый вызов, в базе 0.
8. Итоги и ответы. Код ответа нового платежа и нового возврата — `202`, если в ответе статус `PENDING`, иначе `201`;
   повтор — `200`. Если шаг итога нашёл запись уже закрытой (вебхук или сверка успели раньше, решение 4), ответ — её
   текущее состояние с кодом по тому же правилу. `chargeId` берётся из любого ответа `201` списания (`SUCCEEDED`,
   `PENDING`, `DECLINED`), из ответа `200` статуса и из события; `gatewayRefundId` — из ответа `201` возврата и `200`
   статуса. `failureReason` платежа — `"DECLINED:" + declineCode` (`declineCode` нет или `null` — `"DECLINED:"`),
   `"GATEWAY_REJECTED:" + HTTP-код`, `"NOT_CHARGED"`; возврата — `"FAILED"` на статус `FAILED` от шлюза,
   `"GATEWAY_REJECTED:" + HTTP-код`, `"NOT_REFUNDED"`. `updatedAt` — `clock.instant()` каждого изменения строки.
9. Outbox и аудит. Событие outbox пишет тот же шаг, что меняет состояние. `payload` — JSON-объект с полями ТЗ: деньги —
   строки с двумя знаками, `paidAt` — `Instant.toString()` в UTC, идентификаторы — строки, `reason` — `failureReason`
   платежа, `refundedTotal` — `refundedAmount` платежа после возврата. Аудит: `PAYMENT` / `PAYMENT_SUCCEEDED` с payload
   `invoiceId=…,amount=…,chargeId=…`; `INVOICE` / `INVOICE_PAID` с payload `total=…`, как у ручной оплаты;
   `PAYMENT` / `PAYMENT_REFUNDED` с payload `refundId=…,amount=…,refundedTotal=…`. Других событий аудита и outbox
   платежи и возвраты не пишут. Ручная `pay`, как раньше, пишет только аудит `INVOICE_PAID`, события outbox у неё нет:
   ТЗ не меняет прочие правила счетов, а `payload` `INVOICE_PAID` требует `paymentId`.
   Публикация: фоновая задача раз в `billing.outbox.publish-interval` (новое свойство, `PT1S`) берёт до 100 событий с
   `published_at IS NULL` в порядке `seq`, передаёт каждое порту публикации вне транзакции и ставит
   `published_at = clock.instant()` (`UPDATE … WHERE id = :id AND published_at IS NULL`). Сбой порта останавливает
   партию на этом событии, следующий запуск начинает с него. Адаптер публикации пишет в лог `id`, `seq`, `eventType`,
   `aggregateType`, `aggregateId` и `payload` — в нём только идентификаторы, коды и суммы.
10. Сверка. `POST /api/payments/reconcile` и фоновая задача вызывают один метод сервиса. Отбор —
    `status = 'PENDING' AND created_at <= :cutoff`, где `cutoff = clock.instant() − stuck-after`, в порядке `seq`, до
    100 платежей и до 100 возвратов за прогон, сначала платежи. Для каждой записи — запрос статуса вне транзакции
    (решение 6), затем шаг итога (решение 4). Счётчики: `checked` — проверено записей; `succeeded` и `failed` —
    переведено этим прогоном в `SUCCEEDED` и `FAILED`; `stillPending` — осталось `PENDING` (шлюз ответил `PENDING`,
    временная ошибка); запись, которую между отбором и шагом итога закрыл вебхук, учитывается только в `checked`.
    Фоновая задача — `@Scheduled(fixedDelayString = "${billing.payments.reconcile-interval}",
    initialDelayString = "${billing.payments.reconcile-interval}")` при `@EnableScheduling`: первый прогон — через
    интервал после старта; метод задачи только вызывает сервис. У автонастроенного планировщика один поток: сверка и
    публикация идут по очереди. `stuck-after` должен быть больше длительности цепочки вызовов (с умолчаниями до
    3 × (1 с + 2 с) + 0,6 с = 9,6 с), иначе сверка может закрыть платёж, вызов которого ещё идёт.
11. Настройки. Свойства — записи `@ConfigurationProperties` для `billing.gateway`, `billing.payments` и `billing.outbox`
    в `config` с полями `Duration`; в `application` значения приходят обычными записями без Spring. В
    `application.properties` — все свойства ТЗ с умолчаниями ТЗ и `billing.outbox.publish-interval=PT1S`; секрет —
    `billing.gateway.webhook-secret=${BILLING_GATEWAY_WEBHOOK_SECRET:local-dev-secret}`: каноническое имя переменной
    окружения для этого свойства — `BILLING_GATEWAY_WEBHOOKSECRET`, а эксплуатация задаёт `BILLING_GATEWAY_WEBHOOK_SECRET`.
12. Ошибки HTTP. Новый вид отказа `BillingException` для `401` (`INVALID_SIGNATURE`, `STALE_SIGNATURE`), тело —
    прежнее `{"error", "detail"}`. `ApiExceptionHandler` отвечает `409 {"error": "CONCURRENT_MODIFICATION",
    "detail": "transaction"}` на `ConcurrencyFailureException` и `QueryTimeoutException`; шире обработчик ничего не
    ловит: контрольное `RuntimeException` по-прежнему даёт 500. Новые коды: `401 INVALID_SIGNATURE`,
    `401 STALE_SIGNATURE`, `409 PAYMENT_IN_PROGRESS`, `422 PAYMENT_NOT_REFUNDABLE`, `422 REFUND_EXCEEDS_PAYMENT`.
13. Входные поля. `invoiceId` и `paymentId` пути, `idempotencyKey` — `InputValidator.requireKey` (trim, до 64 символов,
    `^[A-Za-z0-9][A-Za-z0-9._:-]*$`); ключ хранится после trim. Порядок валидации: платёж — `invoiceId`,
    `idempotencyKey`; возврат — `paymentId`, `idempotencyKey`, `amount`. Тело не JSON — `400 VALIDATION body` (прежний
    обработчик) раньше всех проверок. `amount` возврата: после trim не длиннее 64 символов; целая часть — не больше
    12 цифр, и проверяется она до масштабирования (`new BigDecimal` дёшев, а `setScale` для `1E+20000000` идёт секунды);
    не больше двух значащих знаков после точки, как у `Money.parse`; больше `0.00`. Повтор возврата сравнивает `amount`
    как `Money` (`"30"` и `"30.00"` совпадают). `Money.parse` не меняется.
14. Представления. Деньги — строки с двумя знаками, моменты — `Instant.toString()`, отсутствующее значение — `null`;
    `replayed` — `true` только в ответе повтора. `GET /api/payments/{paymentId}/refunds` без платежа —
    `404 NOT_FOUND`, `detail` — `paymentId`; неверный формат идентификатора в новом пути — `400 VALIDATION` с именем
    переменной пути.
15. Тесты. Заглушка шлюза — `com.sun.net.httpserver.HttpServer` на свободном порту, адрес — через
    `@DynamicPropertySource`; часы — тестовый бин `Clock`, который тест переводит. Интеграционные тесты, где это не
    мешает проверке, уменьшают `initial-backoff` и задают большой `reconcile-interval`; ожидание фоновых задач —
    Awaitility.

## Решения владельца

1. Прежняя ручная оплата `POST /api/invoices/{invoiceId}/pay` — убрать или оставить? — Оставить; при платеже `PENDING`
   у счёта — `409 PAYMENT_IN_PROGRESS`.
2. Схема — дописать `schema.sql` или перейти на миграции? — Миграции Flyway; `V1` — нынешний `schema.sql` без изменений.
3. Сверка — только платежи или платежи и возвраты? — Платежи и возвраты.

## Класс риска

высокий — деньги (списание, возврат, остаток, суммы в outbox), время (окно подписи, порог зависания, паузы повторов,
`Clock`), конкурентность (параллельные платежи одного счёта, вебхуки, сверка, возвраты), транзакции (вызов шлюза вне
транзакции, итог — пять записей в одной транзакции, outbox), внешняя система (таймауты, повторы, неизвестный исход),
подпись вебхука и секрет, контракт существующих эндпоинтов (`pay`, `void`), смена способа создания схемы (Flyway),
объём (около 40 файлов, 7 новых эндпоинтов, 4 таблицы).

## Границы правок

- Менять: `src/main/java/com/example/billing/**`; `src/main/resources/application.properties`;
  `src/main/resources/schema.sql` → `src/main/resources/db/migration/V1__baseline.sql` (`git mv`, содержимое не
  менять); `src/main/resources/db/migration/V2__payments.sql` (создать); `build.gradle` — только строка стартера
  Flyway; `src/test/java/**`; `src/acceptanceTest/java/com/example/billing/acceptance/AcceptanceStateHook.java`, если
  каталог есть (удалять строки `refunds`, `payments`, `outbox_events`, `payment_gateway_events` до `invoices`);
  `README.md`; `docs/operations.md`; `risk-waivers.txt` в корне (создать для отказов).
- Не трогать: `gauntlet/`, `.claude/`, `.agents/`, `.github/`, `CLAUDE.md`, `GEMINI.md`, `settings.gradle`, `gradle/`,
  прочие зависимости и версии в `build.gradle`, содержимое `V1__baseline.sql`, `src/acceptanceTest/resources/features/**`
  (новых фич нет, существующий сценарий не меняется), `docs/verified-docs.md`, бины `Clock` и `IdGenerator` в
  `config/PersistenceConfiguration.java` (тесты подменяют часы своим бином), пути и прежние поля существующих
  эндпоинтов, поведение `Money.parse`, `flyway_schema_history` в очистке тестов.
- Общие файлы: `application.properties`, `build.gradle`, `ApiExceptionHandler.java`, `BillingException.java`,
  `InvoiceService.java`, `InvoiceRepository.java`, `JdbcInvoiceRepository.java`, `ServiceConfiguration.java`,
  `BillingTestFixture.java`, `README.md`, `docs/operations.md`. Новые контроллеры, запросы, представления, порты,
  адаптеры и конфигурация платежей — отдельными файлами; в документах — новые строки таблиц без перестановки старых,
  кроме строк, которые задача меняет (`spring.sql.init.mode`, раздел схемы); существующие тесты меняются только
  механически (новые методы портов в стенде) без ослабления assert, каждая такая правка — строкой в описании PR.

## Критерии приёмки

Обозначения: `/payments` — `POST /api/invoices/{invoiceId}/payments`; `/refunds` — `POST /api/payments/{paymentId}/refunds`;
`/webhooks` — `POST /api/payment-gateway/webhooks`; `/reconcile` — `POST /api/payments/reconcile`; «заглушка» —
HTTP-заглушка шлюза в тесте. Каждому критерию — свой тест, имя или `@DisplayName` начинается с `AC-n:`.

Правила ТЗ, которые проверяют критерии.

Шлюз — внешняя система, HTTP, JSON в UTF-8; адрес — `billing.gateway.base-url`; деньги — строкой с двумя знаками
(`"120.50"`), валюта — `billing.gateway.currency`.
- Списание: `POST {base-url}/v1/charges`, заголовки `Content-Type: application/json` и `Idempotency-Key: <paymentId>` —
  один и тот же на всех попытках одного платежа; тело `{"merchantReference": "<paymentId>", "amount": "120.50",
  "currency": "USD", "description": "Invoice <invoiceId>"}`. `201` — `{"chargeId": "ch_…", "status": "SUCCEEDED" |
  "PENDING" | "DECLINED", "declineCode": null | "<код>"}`; `400`, `409`, `422` — запрос отвергнут, повтор не поможет;
  `429`, `5xx`, таймаут, обрыв соединения — временная ошибка.
- Статус списания: `GET {base-url}/v1/charges?merchantReference=<paymentId>` — `200` с тем же телом, что у `201`
  списания, или `404`: шлюз такого списания не создавал.
- Возврат: `POST {base-url}/v1/refunds`, заголовок `Idempotency-Key: <refundId>`, тело `{"chargeId": "ch_…",
  "merchantReference": "<refundId>", "amount": "30.00"}`; `201` — `{"refundId": "re_…", "status": "SUCCEEDED" |
  "FAILED"}`; ошибки — как у списания.
- Статус возврата: `GET {base-url}/v1/refunds?merchantReference=<refundId>` — `200` с телом `201` возврата или `404`.
- Уведомление об итоге списания — вебхук шлюза в сервис.

Настройки — свойства Spring, значения по умолчанию — в `application.properties`, тесты и эксплуатация их
переопределяют. Время — только через бин `Clock` (UTC), как в базе.

| Свойство | По умолчанию | Смысл |
|---|---|---|
| `billing.gateway.base-url` | `http://localhost:8099` | адрес шлюза |
| `billing.gateway.connect-timeout` | `PT1S` | таймаут соединения |
| `billing.gateway.read-timeout` | `PT2S` | таймаут ответа |
| `billing.gateway.max-attempts` | `3` | вызовов шлюза на одну операцию: первый и повторы |
| `billing.gateway.initial-backoff` | `PT0.2S` | пауза перед вторым вызовом; каждая следующая — вдвое больше |
| `billing.gateway.currency` | `USD` | валюта списаний |
| `billing.gateway.webhook-secret` | `local-dev-secret` | ключ подписи вебхуков; в эксплуатации — переменная окружения `BILLING_GATEWAY_WEBHOOK_SECRET` |
| `billing.gateway.signature-tolerance` | `PT5M` | допустимое расхождение времени подписи и часов сервиса |
| `billing.payments.stuck-after` | `PT15M` | платёж или возврат `PENDING` старше этого — предмет сверки |
| `billing.payments.reconcile-interval` | `PT1M` | период фоновой сверки |

Платёж по счёту.
1. `POST /api/invoices/{invoiceId}/payments`, тело `{"idempotencyKey": "pay-1"}`. Платёж всегда на полный `total` счёта.
2. Порядок проверок и отказов: (а) валидация — `400 VALIDATION`, `detail` — имя поля: `invoiceId` (формат ключа
   сервиса), `idempotencyKey` (обязателен, 1–64 символа, формат ключа сервиса); (б) счёта нет — `404 NOT_FOUND`,
   `detail` — `invoiceId`; (в) идемпотентность по `(invoiceId, idempotencyKey)`: платёж с этим ключом у этого счёта уже
   есть — `200` с текущим состоянием платежа и `"replayed": true`, шлюз повторно не вызывается; (г) счёт не `OPEN` —
   `422 INVOICE_NOT_OPEN`, `detail` — статус счёта; (д) у счёта уже есть платёж `PENDING` с другим ключом —
   `409 PAYMENT_IN_PROGRESS`, `detail` — `id` этого платежа.
3. Платёж записывается в статусе `PENDING` (`attempts = 0`, `chargeId = null`) в своей транзакции до вызова шлюза.
   Внутри транзакции БД шлюз не вызывается. Одновременно у счёта не больше одного платежа `PENDING`; ключ
   `(invoiceId, idempotencyKey)` уникален и под параллельными запросами.
4. Вызов шлюза — `POST /v1/charges`; `attempts` — число сделанных вызовов списания. Временная ошибка — повтор после паузы
   `initial-backoff × 2^(n−1)` перед `n+1`-м вызовом; всего не больше `max-attempts` вызовов. `201 SUCCEEDED` — в одной
   транзакции: платёж `SUCCEEDED` с `chargeId`, счёт `PAID` с `paidAt = clock.instant()`, событие outbox `INVOICE_PAID`,
   аудит `PAYMENT` / `PAYMENT_SUCCEEDED` и `INVOICE` / `INVOICE_PAID`; ответ `201`. `201 PENDING` — платёж остаётся
   `PENDING`, сохраняется `chargeId`; ответ `202`. `201 DECLINED` — платёж `FAILED`, `failureReason = "DECLINED:" +
   declineCode`, счёт остаётся `OPEN`, outbox `PAYMENT_FAILED`; ответ `201`. `400`, `409`, `422` от шлюза — без повторов;
   платёж `FAILED`, `failureReason = "GATEWAY_REJECTED:" + код`, outbox `PAYMENT_FAILED`; ответ `201`. Повторы исчерпаны
   — исход неизвестен (шлюз мог принять списание): платёж остаётся `PENDING` без `chargeId`, его закроет сверка; ответ
   `202`.
5. Представление платежа (`PaymentView`): `{"id", "invoiceId", "accountId", "amount", "refundedAmount", "status",
   "chargeId", "failureReason", "attempts", "createdAt", "updatedAt", "replayed"}`. Статусы: `PENDING`, `SUCCEEDED`,
   `FAILED`, `PARTIALLY_REFUNDED`, `REFUNDED`. `refundedAmount` — сумма успешных возвратов, `"0.00"` по умолчанию.
6. Чтение: `GET /api/payments/{paymentId}` — `200` платёж с `"replayed": false`, `404 NOT_FOUND`;
   `GET /api/invoices/{invoiceId}/payments` — `200` платежи счёта в порядке создания, `404 NOT_FOUND` без счёта.

Вебхук шлюза: `POST /api/payment-gateway/webhooks`, тело `{"eventId": "evt_…", "type": "charge.succeeded" |
"charge.declined", "chargeId": "ch_…", "merchantReference": "<paymentId>", "occurredAt": "2027-03-01T10:00:00Z",
"declineCode": null | "<код>"}`.
1. Подпись проверяется до разбора тела, по сырым байтам запроса. Заголовок `Gateway-Signature: t=<секунды Unix>,v1=<подпись>`;
   подпись — HMAC-SHA256 по строке `<t>.<сырое тело>` с ключом `billing.gateway.webhook-secret` (оба в UTF-8),
   шестнадцатеричная, в нижнем регистре. Заголовка нет или он не в этом формате — `401 INVALID_SIGNATURE`, `detail` —
   `Gateway-Signature`; `|clock.instant() − t| > signature-tolerance` — `401 STALE_SIGNATURE`, `detail` — `t`; подпись не
   совпала (сравнение за постоянное время) — `401 INVALID_SIGNATURE`, `detail` — `v1`.
2. Тело не JSON или нет обязательного поля — `400 VALIDATION`, `detail` — имя поля или `body`.
3. Событие с этим `eventId` уже принято — `200 {"eventId", "outcome": "DUPLICATE"}`, без изменений. Принятые события
   хранятся; `eventId` уникален и под параллельными запросами.
4. Платежа с `id = merchantReference` нет — `200 {"eventId", "outcome": "UNKNOWN_PAYMENT"}`.
5. Платёж не `PENDING` — `200 {"eventId", "outcome": "ALREADY_FINAL"}`, без изменений.
6. `charge.succeeded` — как `201 SUCCEEDED` платежа, `chargeId` — из события, `paidAt` — `occurredAt`;
   `charge.declined` — как `201 DECLINED`. Ответ `200 {"eventId", "outcome": "APPLIED"}`.
7. Повторная доставка, параллельные доставки и сверка не дают второго `INVOICE_PAID` и второй смены статуса: у счёта не
   больше одного события `INVOICE_PAID` за всё время.

Outbox. Таблица `outbox_events` — договор с другими сервисами, тесты читают её напрямую:

| Колонка | Тип |
|---|---|
| `id` | `VARCHAR(64)`, первичный ключ |
| `seq` | `BIGINT`, автоинкремент, уникален |
| `aggregate_type` | `VARCHAR(64)`: `INVOICE` или `PAYMENT` |
| `aggregate_id` | `VARCHAR(64)` |
| `event_type` | `VARCHAR(64)` |
| `payload` | `VARCHAR(4000)`, JSON |
| `created_at` | `TIMESTAMP WITH TIME ZONE` |
| `published_at` | `TIMESTAMP WITH TIME ZONE`, `NULL` до публикации |

| Событие | Агрегат | `payload` |
|---|---|---|
| `INVOICE_PAID` | `INVOICE`, `invoiceId` | `{"invoiceId", "accountId", "subscriptionId", "paymentId", "amount", "paidAt"}` |
| `PAYMENT_FAILED` | `PAYMENT`, `paymentId` | `{"paymentId", "invoiceId", "reason"}` |
| `PAYMENT_REFUNDED` | `PAYMENT`, `paymentId` | `{"paymentId", "refundId", "amount", "refundedTotal"}` |

Событие пишется в той же транзакции, что и смена состояния. Публикация: фоновая задача выбирает неопубликованные события
в порядке `seq`, передаёт их порту публикации и ставит `published_at`. Адаптер публикации пишет событие в лог; брокер —
вне задачи.

Частичный возврат.
1. `POST /api/payments/{paymentId}/refunds`, тело `{"idempotencyKey": "ref-1", "amount": "30.00"}`.
2. Порядок проверок и отказов: (а) валидация — `400 VALIDATION`, `detail` — имя поля: `paymentId`, `idempotencyKey` (как
   у платежа), `amount` (строго больше `0.00`, не больше двух знаков); (б) платежа нет — `404 NOT_FOUND`, `detail` —
   `paymentId`; (в) идемпотентность по `(paymentId, idempotencyKey)`: тот же `amount` — `200` с текущим состоянием
   возврата и `"replayed": true`; другой `amount` — `409 IDEMPOTENCY_CONFLICT`, `detail` — `idempotencyKey`; (г) платёж
   не `SUCCEEDED` и не `PARTIALLY_REFUNDED` — `422 PAYMENT_NOT_REFUNDABLE`, `detail` — статус платежа; (д) `amount`
   больше остатка `payment.amount − refundedAmount − сумма возвратов PENDING` — `422 REFUND_EXCEEDS_PAYMENT`, `detail` —
   остаток строкой денег.
3. Возврат записывается `PENDING` в своей транзакции, затем `POST /v1/refunds` с повторами, как у списания.
   `201 SUCCEEDED` — в одной транзакции: возврат `SUCCEEDED`, `refundedAmount` платежа растёт на `amount`, статус платежа
   `PARTIALLY_REFUNDED` или `REFUNDED` (когда `refundedAmount == amount` платежа), outbox `PAYMENT_REFUNDED`, аудит
   `PAYMENT` / `PAYMENT_REFUNDED`; ответ `201`. `201 FAILED` или `400`, `409`, `422` — возврат `FAILED`, платёж не
   меняется; ответ `201`. Повторы исчерпаны — возврат остаётся `PENDING`, ответ `202`; его закроет сверка.
4. Представление возврата: `{"id", "paymentId", "amount", "status", "gatewayRefundId", "failureReason", "createdAt",
   "updatedAt", "replayed"}`; статусы `PENDING`, `SUCCEEDED`, `FAILED`. `GET /api/payments/{paymentId}/refunds` —
   возвраты в порядке создания.
5. Сумма успешных и ожидающих возвратов платежа не превышает его `amount` и под параллельными запросами. Счёт после
   возврата остаётся `PAID`.

Сверка зависших операций.
1. Фоновая задача раз в `reconcile-interval` и вызов `POST /api/payments/reconcile` проверяют платежи и возвраты
   `PENDING`, у которых `createdAt <= clock.instant() − stuck-after`. Ответ вызова — `200 {"checked": n,
   "succeeded": n, "failed": n, "stillPending": n}`.
2. Платёж — `GET /v1/charges?merchantReference=<paymentId>`: `SUCCEEDED` — как `charge.succeeded` (`paidAt` —
   `clock.instant()`); `DECLINED` — как `charge.declined`; `PENDING` — без изменений; `404` — платёж `FAILED`,
   `failureReason = "NOT_CHARGED"`, outbox `PAYMENT_FAILED`; временная ошибка — без изменений.
3. Возврат — `GET /v1/refunds?merchantReference=<refundId>`: `SUCCEEDED` и `FAILED` — как ответ `201` возврата; `404` —
   возврат `FAILED`, `failureReason = "NOT_REFUNDED"`; временная ошибка — без изменений.
4. Сверка и вебхук для одного платежа меняют его статус один раз; транзакция БД во время вызова шлюза не открыта.

Прежние операции со счётом. `POST /api/invoices/{invoiceId}/pay` (ручная отметка об оплате вне шлюза) остаётся, но при
платеже `PENDING` у счёта — `409 PAYMENT_IN_PROGRESS`, `detail` — `id` платежа. `POST /api/invoices/{invoiceId}/void` при
платеже `PENDING` — `409 PAYMENT_IN_PROGRESS`, `detail` — `id` платежа. Остальные правила счетов, подписок и
потребления не меняются.

Миграция схемы. Схема переходит на версионные миграции Flyway (версия — из BOM Spring Boot сборки): `V1__baseline.sql` —
нынешний `schema.sql` без изменений, `V2__payments.sql` — таблицы и индексы этой задачи. `schema.sql` удаляется,
`spring.sql.init.mode=never`. После старта в `flyway_schema_history` — версии `1` и `2`.

Данные примеров. Тариф `PAY_M`: `MONTHLY`, `basePrice` 60.25, `includedUnits` 100, `overageUnitPrice` 0.10.
Организация A, подписка на `PAY_M` × 2 с 2027-03-01; её стартовый счёт S — `RECURRING`, `total` 120.50, `OPEN`. Часы —
бин `Clock` теста на T0 = 2027-03-10T12:00:00Z (Unix 1804680000); модульные тесты — на часах `BillingTestFixture` с
тем же моментом. Заглушка по умолчанию: `POST /v1/charges` — `201 {"chargeId": "ch_1", "status": "SUCCEEDED",
"declineCode": null}`, `POST /v1/refunds` — `201 {"refundId": "re_1", "status": "SUCCEEDED"}`. Подпись вебхука по
умолчанию — секретом `local-dev-secret` и `t` = 1804680000. Вектор подписи: тело (146 байт, без пробелов)
`{"eventId":"evt_1","type":"charge.succeeded","chargeId":"ch_1","merchantReference":"pay-1","occurredAt":"2027-03-10T11:59:00Z","declineCode":null}`,
`t` = `1804680000`, секрет `local-dev-secret` → `v1=d453ef16060432e0a868a51533d1470ffe5ead7d75d6c9288fefd477a508e01e`.

Чёрный ящик — запрос и наблюдаемый исход: ответ, состояние, сообщение.

| AC | Условие | Действие | Ожидаемый исход | Тест |
|---|---|---|---|---|
| AC-1 | Счёт S `OPEN`, заглушка по умолчанию | `/payments` `{"idempotencyKey": "pay-1"}` | `201` `{"id", "invoiceId": S, "accountId": A, "amount": "120.50", "refundedAmount": "0.00", "status": "SUCCEEDED", "chargeId": "ch_1", "failureReason": null, "attempts": 1, "createdAt": "2027-03-10T12:00:00Z", "updatedAt": "2027-03-10T12:00:00Z", "replayed": false}`. Заглушка получила ровно один `POST /v1/charges`: `Content-Type: application/json`, `Idempotency-Key` = `id` платежа, тело `{"merchantReference": <id>, "amount": "120.50", "currency": "USD", "description": "Invoice <S>"}`. `GET /api/invoices/S` → `PAID`, `paidAt` T0. В `outbox_events` одна строка `INVOICE` / S / `INVOICE_PAID`, `payload` `{"invoiceId": S, "accountId": A, "subscriptionId", "paymentId": <id>, "amount": "120.50", "paidAt": "2027-03-10T12:00:00Z"}`, `created_at` T0. Аудит: `PAYMENT` / `<id>` / `PAYMENT_SUCCEEDED` и `INVOICE` / S / `INVOICE_PAID` | интеграционный и модульный |
| AC-2 | Счёт S, `billing.gateway.currency` = `EUR` | `/payments` | тело списания содержит `"currency": "EUR"` | модульный (адаптер шлюза на заглушке) |
| AC-3 | Заглушка: `201 {"chargeId": "ch_2", "status": "PENDING", "declineCode": null}` | `/payments` `pay-1` | `202`, `PENDING`, `chargeId` `"ch_2"`, `attempts` 1, `failureReason` `null`; счёт `OPEN`; в outbox и аудите новых строк нет | интеграционный |
| AC-4 | Заглушка: `201 {"chargeId": "ch_3", "status": "DECLINED", "declineCode": "insufficient_funds"}` | `/payments` `pay-1`, затем `pay-2` с ответом по умолчанию | первый → `201`, `FAILED`, `failureReason` `"DECLINED:insufficient_funds"`, `chargeId` `"ch_3"`, `attempts` 1; счёт `OPEN`, `paidAt` `null`; outbox `PAYMENT` / `<id>` / `PAYMENT_FAILED`, `payload` `{"paymentId", "invoiceId": S, "reason": "DECLINED:insufficient_funds"}`; при `declineCode` `null` — `"DECLINED:"`. Второй → `201 SUCCEEDED`: отказ не мешает новой попытке | интеграционный и модульный |
| AC-5 | Заглушка: `400`, `409` или `422` | `/payments` | ровно один вызов шлюза; `201`, `FAILED`, `failureReason` `"GATEWAY_REJECTED:400"` (`:409`, `:422`), `attempts` 1; outbox `PAYMENT_FAILED` с этим `reason`; счёт `OPEN` | модульный (строка на код) и интеграционный (`422`) |
| AC-6 | Заглушка: `503`, затем `429`, затем `201 SUCCEEDED`; отдельно — первый ответ задержан дольше `read-timeout` (в тесте `read-timeout` PT0.3S, задержка 1 с), второй — `201 SUCCEEDED` | `/payments` | 3 вызова и 2 вызова; у всех вызовов одного платежа одинаковые `Idempotency-Key` и тело; `201 SUCCEEDED`, `attempts` 3 и 2 | интеграционный |
| AC-7 | Заглушка всегда `503`; всегда `500`; всегда задержка дольше `read-timeout`; адрес шлюза — закрытый порт | `/payments` | ровно `max-attempts` = 3 вызова (на закрытый порт — 3 попытки соединения); `202`, `PENDING`, `chargeId` `null`, `failureReason` `null`, `attempts` 3; счёт `OPEN`; строк outbox нет. При `max-attempts` = 1 — один вызов, `attempts` 1 | интеграционный (`503`, закрытый порт) и модульный |
| AC-8 | Модульный стенд; порт ожидания записывает длительности | временная ошибка на каждом вызове | умолчания → паузы `PT0.2S`, `PT0.4S`; `max-attempts` 5 и `initial-backoff` PT0.1S → `PT0.1S`, `PT0.2S`, `PT0.4S`, `PT0.8S`; после итога или отказа `400`/`409`/`422` пауз и вызовов больше нет; часы стенда за тест не двигаются, тест не ждёт реального времени | модульный |
| AC-9 | Заглушка держит первый `POST /v1/charges` до сигнала теста; `read-timeout` PT5S | `/payments` `pay-1` в отдельном потоке; пока вызов висит: `GET /api/invoices/S/payments`, `POST /api/invoices/S/pay`, `/payments` с `pay-2` и с `pay-1` | список — один платёж `PENDING`, `attempts` 0, `chargeId` `null`; `pay` → `409 PAYMENT_IN_PROGRESS`, `detail` = `id` платежа; `pay-2` → `409 PAYMENT_IN_PROGRESS`; `pay-1` → `200`, `PENDING`, `"replayed": true`; все три ответа приходят, пока заглушка держит вызов, второго вызова шлюза нет; после сигнала первый запрос отвечает `201 SUCCEEDED` | интеграционный |
| AC-10 | После AC-1; после AC-4 | повтор `pay-1`, в том числе `" pay-1 "` | `200`, тот же `id`, текущее состояние (`SUCCEEDED` или `FAILED`), `"replayed": true`; новых вызовов шлюза, строк outbox и аудита нет; повтор отвечает и при счёте `PAID` | интеграционный и модульный |
| AC-11 | Счёт S и варианты состояния | `/payments`, каждый запрос нарушает свой шаг и, где можно, все следующие | (а) `400 VALIDATION`: `invoiceId` `"bad id"` (в пути `bad%20id`) → `invoiceId`, в том числе без ключа; ключа нет, `null`, `""`, `"   "`, 65 символов, `"bad key"` → `idempotencyKey`; тело не JSON → `body`; ключ из 64 символов проходит. (б) неизвестный счёт → `404 NOT_FOUND`, `detail` = `invoiceId`; с неверным ключом — сначала `400 idempotencyKey`. (в) повтор — AC-10, раньше (г). (г) счёт `PAID` или `VOID` → `422 INVOICE_NOT_OPEN`, `detail` `"PAID"` или `"VOID"`. (д) у счёта платёж `PENDING` с другим ключом → `409 PAYMENT_IN_PROGRESS`, `detail` = его `id`. При каждом отказе шлюз не вызывается, новых строк нет | модульный (строка на шаг) и интеграционный (каждый код один раз) |
| AC-12 | Счёт S с платежами `pay-1` (`FAILED`) и `pay-2` (`SUCCEEDED`), созданными при одних часах | `GET /api/payments/{id}`; `GET /api/invoices/S/payments`; неизвестные и неверные идентификаторы | `200`, поля AC-1, `"replayed": false`; список — `pay-1`, затем `pay-2`, у каждого `"replayed": false`; счёт без платежей → `[]`; неизвестный платёж или счёт → `404 NOT_FOUND`, `detail` = идентификатор; `"bad id"` → `400 VALIDATION` `paymentId` или `invoiceId` | интеграционный |
| AC-13 | Счёт с платежом `PENDING`; счёт без платежей; счёт только с платежом `FAILED` | `POST /api/invoices/{id}/pay` и `POST /api/invoices/{id}/void` | при `PENDING` → `409 PAYMENT_IN_PROGRESS`, `detail` = `id` платежа, счёт не меняется; без `PENDING` — как раньше: `pay` → `200 PAID`, `paidAt` = `clock.instant()`, `void` → `200 VOID`; повторный `pay` → `422 INVOICE_NOT_OPEN`; ручная оплата строки outbox не пишет | модульный и интеграционный |
| AC-14 | Платёж `PENDING`; событие `evt_1` по нему | `/webhooks` с вариантами заголовка | нет заголовка; `garbage`; `t=abc,v1=<hex>`; `v1=<hex>,t=<t>`; `t=<t>`; `t=<t>,v1=`; `t=<t>, v1=<hex>` → `401 INVALID_SIGNATURE`, `detail` `"Gateway-Signature"`. `t` = 1804679699, 1804680301 и 999999999999999999 → `401 STALE_SIGNATURE`, `detail` `"t"`; `t` = 1804679700 и 1804680300 с верной подписью → обработано. Подпись другим секретом, тело изменено на один байт после подписи, `v1` в верхнем регистре → `401 INVALID_SIGNATURE`, `detail` `"v1"`. Устаревший `t` с неверной подписью → `STALE_SIGNATURE`; нет заголовка и тело не JSON → `401`, не `400`; заголовок из 4000 символов → `401` быстрее 1 с. После любого `401` ничего не меняется и событие не сохранено: та же доставка с верной подписью → `APPLIED` | модульный (проверка подписи) и интеграционный |
| AC-15 | Вектор подписи из «Данных примеров»; платёж `PENDING` | проверка вектора; доставка тела с пробелами, переводами строк и другим порядком ключей, подписанного как есть; то же тело, подписанное в сжатом виде | вектор принят, вектор с одной изменённой цифрой `v1` отвергнут; тело как есть → `APPLIED`; подпись сжатого вида → `401 INVALID_SIGNATURE`, `detail` `"v1"` | модульный и интеграционный |
| AC-16 | Верная подпись над телом | тело `not json`, `[]`, пустое; поля по одному отсутствуют или пустые; `type` `"charge.refunded"`; `occurredAt` `"2027-03-10"` и строка из 10 000 символов; `eventId` из 201 символа | `400 VALIDATION`: нечитаемое тело и не объект → `body`; первое отсутствующее поле в порядке `eventId`, `type`, `chargeId`, `merchantReference`, `occurredAt` → его имя; неверный `type` → `type`; неверный `occurredAt` → `occurredAt`; длинный `eventId` → `eventId`; `declineCode` нет или `null` — принимается; событие с `400` не сохранено | модульный и интеграционный |
| AC-17 | Платёж `PENDING` (AC-3 или AC-7) | `charge.succeeded`, `chargeId` `"ch_9"`, `occurredAt` `"2027-03-10T11:59:00Z"`; отдельно — `charge.declined` с `declineCode` `"card_declined"` | первое → `200 {"eventId": "evt_1", "outcome": "APPLIED"}`; платёж `SUCCEEDED`, `chargeId` `"ch_9"`, `updatedAt` T0; счёт `PAID`, `paidAt` `"2027-03-10T11:59:00Z"`; outbox `INVOICE_PAID` с этим `paidAt`; аудит `PAYMENT_SUCCEEDED` и `INVOICE_PAID`. Второе → `APPLIED`; платёж `FAILED`, `failureReason` `"DECLINED:card_declined"`, `chargeId` из события; счёт `OPEN`; outbox `PAYMENT_FAILED` | интеграционный и модульный |
| AC-18 | После AC-17; платежа `unknown-1` нет; платёж `SUCCEEDED` или `FAILED` | повтор `evt_1`; событие `evt_2` по `unknown-1` и его повтор; событие `evt_3` по закрытому платежу и его повтор | `evt_1` → `DUPLICATE`, платёж, счёт, outbox и аудит не меняются; `evt_2` → `UNKNOWN_PAYMENT`, повтор → `DUPLICATE`; `evt_3` → `ALREADY_FINAL` без изменений, повтор → `DUPLICATE` | интеграционный и модульный |
| AC-19 | Платёж `PENDING` | параллельно, не меньше 10 потоков: 10 одинаковых доставок `evt_1`; 10 доставок `charge.succeeded` с разными `eventId`; доставка `charge.succeeded` и `/reconcile` одновременно (заглушка `GET` → `200 SUCCEEDED`, часы после порога) | одинаковые → ровно один `APPLIED`, девять `DUPLICATE`; разные → один `APPLIED`, девять `ALREADY_FINAL`; во всех прогонах статус платежа меняется один раз, у счёта ровно одна строка `INVOICE_PAID` в outbox и одно событие аудита `PAYMENT_SUCCEEDED`; ответов 5xx нет | интеграционный |
| AC-20 | Платёж `PENDING` создан в T0 (AC-7); `stuck-after` PT15M | часы — `2027-03-10T12:14:59Z`, `/reconcile`; затем часы — `2027-03-10T12:15:00Z` и ответы заглушки на `GET /v1/charges?merchantReference=<id>` по вариантам | 12:14:59 → `{"checked": 0, "succeeded": 0, "failed": 0, "stillPending": 0}`, вызовов нет. 12:15:00: `200 SUCCEEDED`, `chargeId` `"ch_7"` → `{"checked": 1, "succeeded": 1, "failed": 0, "stillPending": 0}`, платёж `SUCCEEDED`, `chargeId` `"ch_7"`, счёт `PAID`, `paidAt` 12:15:00, outbox `INVOICE_PAID`, аудит; `200 DECLINED` → `failed` 1, `"DECLINED:<код>"`, outbox `PAYMENT_FAILED`; `200 PENDING` → `stillPending` 1 без изменений; `404` → `failed` 1, `FAILED`, `"NOT_CHARGED"`, outbox `PAYMENT_FAILED`; `503` или задержка дольше `read-timeout` → `stillPending` 1 без изменений, один вызов за прогон. Платежи `SUCCEEDED` и `FAILED` не проверяются | интеграционный и модульный |
| AC-21 | Возврат `PENDING` создан в T0 (повторы исчерпаны) у платежа `SUCCEEDED` 120.50; в T0 ещё платёж `PENDING` другого счёта | часы — 12:15:00, `/reconcile`, ответы `GET /v1/refunds?merchantReference=<refundId>` по вариантам | `200 SUCCEEDED`, `refundId` `"re_7"` → возврат `SUCCEEDED`, `gatewayRefundId` `"re_7"`, платёж и outbox — как в AC-23; `200 FAILED` → возврат `FAILED`, `failureReason` `"FAILED"`, платёж не меняется; `404` → `FAILED`, `"NOT_REFUNDED"`; `503` → без изменений. Счётчики суммируют платежи и возвраты: `checked` 2 | интеграционный и модульный |
| AC-22 | `reconcile-interval` PT0.2S, `stuck-after` PT1M; платёж `PENDING` после исчерпанных повторов; заглушка `GET` → `200 SUCCEEDED` | часы теста — T0 + 2 мин, `/reconcile` не вызывается; отдельный контекст с `reconcile-interval` PT1H | платёж `SUCCEEDED` и счёт `PAID` не позже чем через 5 с; при PT1H фоновых вызовов `GET` за время теста нет: первый прогон — через интервал после старта | интеграционный |
| AC-23 | Платёж `SUCCEEDED` 120.50, `chargeId` `"ch_1"` | `/refunds` `{"idempotencyKey": "ref-1", "amount": "30.00"}`; затем `ref-2` на 90.50; затем `ref-3` на 0.01 | `201` `{"id", "paymentId", "amount": "30.00", "status": "SUCCEEDED", "gatewayRefundId": "re_1", "failureReason": null, "createdAt", "updatedAt", "replayed": false}`; заглушка получила один `POST /v1/refunds` с `Idempotency-Key` = `id` возврата и телом `{"chargeId": "ch_1", "merchantReference": <id возврата>, "amount": "30.00"}`; `GET /api/payments/{id}` → `refundedAmount` `"30.00"`, `PARTIALLY_REFUNDED`; outbox `PAYMENT` / `<paymentId>` / `PAYMENT_REFUNDED`, `payload` `{"paymentId", "refundId", "amount": "30.00", "refundedTotal": "30.00"}`; аудит `PAYMENT` / `<paymentId>` / `PAYMENT_REFUNDED`; счёт `PAID`. `ref-2` → `REFUNDED`, `refundedAmount` `"120.50"`, `refundedTotal` `"120.50"`. `ref-3` → `422 PAYMENT_NOT_REFUNDABLE`, `detail` `"REFUNDED"` | интеграционный и модульный |
| AC-24 | Платёж `SUCCEEDED` 120.50 | возврат 30.00 при ответах заглушки: `201 {"refundId": "re_2", "status": "FAILED"}`; `400`, `409`, `422`; `503`, затем `201 SUCCEEDED`; всегда `503` | `FAILED` → `201`, возврат `FAILED`, `failureReason` `"FAILED"`, платёж не меняется, строк outbox нет; `400`/`409`/`422` → один вызов, `"GATEWAY_REJECTED:<код>"`; `503`, затем успех → 2 вызова с одним `Idempotency-Key`, `201 SUCCEEDED`; всегда `503` → 3 вызова, `202 PENDING`, платёж не меняется | модульный и интеграционный |
| AC-25 | После AC-23 (`ref-1` на 30.00) | повтор `ref-1` с `"30.00"` и `"30"`; `ref-1` с `"31.00"`; повтор `ref-1` после `REFUNDED` | `200`, тот же возврат, `"replayed": true`, без вызова шлюза; другая сумма → `409 IDEMPOTENCY_CONFLICT`, `detail` `"ref-1"`; повтор после `REFUNDED` → `200`: повтор проверяется раньше статуса платежа | модульный и интеграционный |
| AC-26 | Платежи в разных статусах | `/refunds`, каждый запрос нарушает свой шаг и, где можно, все следующие | (а) `400 VALIDATION`: `paymentId` `"bad id"` → `paymentId`; ключ — как в AC-11 → `idempotencyKey`; `amount` нет, `"0.00"`, `"-1.00"`, `"30.001"`, `"abc"`, `"1E+20000000"` (ответ быстрее 1 с), `"1000000000000.00"` → `amount`; `"0.01"` проходит валидацию. (б) неизвестный платёж → `404 NOT_FOUND`, `detail` = `paymentId`. (в) повтор — AC-25. (г) платёж `PENDING`, `FAILED`, `REFUNDED` → `422 PAYMENT_NOT_REFUNDABLE`, `detail` — статус. (д) после `ref-1` на 30.00 (`SUCCEEDED`) и `ref-2` на 50.00 (`PENDING`) остаток 40.50: `"40.51"` → `422 REFUND_EXCEEDS_PAYMENT`, `detail` `"40.50"`; `"40.50"` проходит. При отказе шлюз не вызывается, новых строк нет | модульный (строка на шаг) и интеграционный (каждый код один раз) |
| AC-27 | Платёж с возвратами `ref-1`, `ref-2`, созданными при одних часах; платёж без возвратов | `GET /api/payments/{id}/refunds`; неизвестный платёж | возвраты в порядке создания с полями AC-23 и `"replayed": false`; без возвратов → `[]`; неизвестный → `404 NOT_FOUND`, `detail` = `paymentId` | интеграционный |
| AC-28 | Платёж `SUCCEEDED` 120.50; заглушка отвечает `201 SUCCEEDED` с задержкой 100 мс | параллельно, не меньше 10 потоков: 10 возвратов по 20.00 с разными ключами; 10 одинаковых `ref-x` на 20.00 | разные ключи → ровно 6 ответов `201`, 4 — `422 REFUND_EXCEEDS_PAYMENT`; `refundedAmount` `"120.00"` = сумма возвратов `SUCCEEDED`, статус `PARTIALLY_REFUNDED`; одинаковые → один возврат и один вызов шлюза, остальные `200` с `"replayed": true`; сумма возвратов `SUCCEEDED` и `PENDING` ни в один момент не больше 120.50; ответов 5xx нет | интеграционный |
| AC-29 | Счёт S; заглушка отвечает `201 SUCCEEDED` с задержкой 200 мс | параллельно, не меньше 10 потоков: 10 `/payments` с разными ключами; 10 одинаковых `pay-1`; `pay-1` одновременно с `POST /api/invoices/S/pay` и отдельно с `void`, 20 повторов на новых счетах | разные ключи → ровно один платёж, один вызов шлюза, один `201`, остальные `409 PAYMENT_IN_PROGRESS` или `422 INVOICE_NOT_OPEN`; одинаковые → один платёж и один вызов, остальные `200` с `"replayed": true`; с `pay` или `void` выигрывает ровно одна операция: либо платёж (тогда ручная → `409` или `422`), либо ручная (тогда платёж → `422 INVOICE_NOT_OPEN` без вызова шлюза); у счёта не больше одной строки `INVOICE_PAID` в outbox; ответов 5xx нет | интеграционный |
| AC-30 | Три неопубликованных события, порт публикации в памяти; интеграционно — после AC-1 | прогон публикации; порт падает на втором событии, затем прогон без сбоя | порт получает события в порядке `seq`, `published_at` = `clock.instant()`; при сбое первое опубликовано, второе и третье — `NULL`, следующий прогон начинает со второго; опубликованные повторно не передаются; интеграционно `published_at` строки `INVOICE_PAID` заполнен не позже чем через 5 с при умолчании `PT1S`; адаптер публикации пишет строку лога с `id` и `eventType` события | модульный и интеграционный |
| AC-31 | После AC-1, AC-4 и AC-23 | чтение `outbox_events` и `INFORMATION_SCHEMA.COLUMNS` | колонки, типы и длины — по таблице ТЗ, `published_at` допускает `NULL`; `seq` растёт в порядке записи; `payload` — JSON-объект ровно с полями своего события, деньги — строки с двумя знаками, `paidAt` — ISO-8601 в UTC | интеграционный |
| AC-32 | Пустая БД | старт приложения | `SELECT version, success FROM flyway_schema_history WHERE version IS NOT NULL ORDER BY installed_rank` → `("1", TRUE)`, `("2", TRUE)`; `src/main/resources/schema.sql` нет; `V1__baseline.sql` побайтно равен прежнему `schema.sql`; `spring.sql.init.mode=never`; прежние тесты зелёные | интеграционный и проверка диффа |
| AC-33 | Умолчания и переопределения | чтение `application.properties`; контексты с `max-attempts` 1, `signature-tolerance` PT1M, `read-timeout` PT0.3S | в файле — 10 свойств ТЗ с умолчаниями ТЗ и `billing.outbox.publish-interval=PT1S`, секрет — `${BILLING_GATEWAY_WEBHOOK_SECRET:local-dev-secret}`; `max-attempts` 1 → один вызов; `t` = T0 − 61 с → `STALE_SIGNATURE`; задержка заглушки 1 с → временная ошибка примерно через 0,3 с | интеграционный |
| AC-34 | Организации, подписки и счета без платежей | прежние эндпоинты | пути, поля, коды и порядок проверок не меняются; `billing_lifecycle.feature` (если каталог приёмки есть) и `BillingApiTest` без правок зелёные; новые коды отказов появляются только на новых эндпоинтах и в `pay`/`void` при платеже `PENDING` | интеграционный |

Код — транзакции, конкурентность, слои, деньги и время.

| AC | Требование | Как проверить | Тест |
|---|---|---|---|
| AC-35 | Вызов шлюза — вне транзакции БД | обёртка порта шлюза в интеграционном тесте проверяет `TransactionSynchronizationManager.isActualTransactionActive() == false` на каждом списании, возврате и запросе статуса (платёж, возврат, сверка); вместе с AC-9 | интеграционный |
| AC-36 | Итог — одна транзакция: сбой на последней записи откатывает весь шаг | `@MockitoSpyBean` на `AuditEventRepository` бросает `RuntimeException` на `INVOICE_PAID` (итог по ответу шлюза, вебхуку, сверке) и на `PAYMENT_REFUNDED`: после ответа `500` платёж `PENDING`, счёт `OPEN`, строк outbox и аудита этого шага нет, событие вебхука не сохранено (та же доставка затем → `APPLIED`); у возврата — `PENDING` и прежний `refundedAmount`; следующая сверка закрывает запись | интеграционный |
| AC-37 | Переход из `PENDING` условный | порт в памяти отвечает «запись уже закрыта» на условный переход: шаг не пишет счёт, outbox и аудит, ответ — текущее состояние с кодом `201`; для возврата — то же | модульный |
| AC-38 | Классификация ответов шлюза | строка на случай: `201` `SUCCEEDED`, `PENDING`, `DECLINED`; `400`, `409`, `422` → отказ без повторов; `429`, `500`, `502`, `503`, `504`, таймаут ответа, отказ соединения → повтор; `200`, `202`, `301`, `401`, `403`, `404` на `POST`, `201` с нечитаемым телом, неизвестным `status`, пустым `chargeId` или `chargeId` из 201 символа → временная ошибка; запрос статуса: `200` → итог, `404` → не создавалось, прочее → без изменений и без повтора | модульный (адаптер шлюза на заглушке `HttpServer`) |
| AC-39 | Время только из `Clock` | `createdAt`, `updatedAt`, `paidAt` (ответ шлюза и сверка), `created_at` и `published_at` outbox, время аудита, давность подписи и порог сверки берутся из бина `Clock`; `Instant.now()` и `System.currentTimeMillis()` в коде нет; паузы повторов от `Clock` не зависят (AC-8) | модульный |
| AC-40 | Слои | `domain` — без Spring, Jackson, JDBC и HTTP; `RestClient` и JSON шлюза — в адаптере; контроллеры только переводят HTTP; фоновые задачи только вызывают сервисы; шаги записи — методы отдельного бина (решение 3) | тест архитектуры проекта, где он есть; ревью импортов |
| AC-41 | Секрет и подпись не утекают | значение `billing.gateway.webhook-secret` и заголовка `Gateway-Signature` не попадает в логи, тексты исключений, ответы, аудит и outbox; ответ `401` содержит только код и имя поля | модульный (`OutputCaptureExtension`) |
| AC-42 | Временные ошибки БД → `409` | обработчик на `CannotAcquireLockException` и `QueryTimeoutException` → `409 {"error": "CONCURRENT_MODIFICATION", "detail": "transaction"}`, контрольное `RuntimeException` → 500; интеграционно тестовая транзакция держит строку счёта S `FOR UPDATE` дольше таймаута блокировки → `/payments` → `409` примерно через 2 с, платёж не создан, шлюз не вызван | модульный и интеграционный |
| AC-43 | Документы | `README.md`: строки HTTP API семи эндпоинтов, `409 PAYMENT_IN_PROGRESS` у `pay` и `void`, новые коды отказов, инварианты платежа, вебхука, outbox, возврата и сверки; `docs/operations.md`: свойства и переменная `BILLING_GATEWAY_WEBHOOK_SECRET`, Flyway и `spring.sql.init.mode=never`, новые таблицы, события outbox, события аудита `PAYMENT_SUCCEEDED`, `PAYMENT_REFUNDED` и `INVOICE_PAID` по платежу | ревью диффа |

## Риски

Классы `gauntlet/risks.md`, которые создаст изменение: строки затрагиваемых файлов в выводе
`python3 gauntlet/tools/risk_map.py --all` и триггеры, которые появятся с правкой. Каждому классу — критерий приёмки с
тестом с меткой класса или «не применимо» с причиной (строка `risk-waivers.txt` в корне, `risk.waivers` в
`gauntlet.properties`). Пути — от `src/main/java/com/example/billing/`. Карта читает ширину колонок из миграций; перенос
`schema.sql` без правок (`git mv`) новых триггеров не даёт. `riskProbes` пробует новые эндпоинты: `amount` =
`"1E+20000000"` должен уложиться в 2 с; проба обработчика требует `409` или `503` на `ConcurrencyFailureException` у
каждого нового контроллера; вебхук без подписи отвечает `401`, а не 5xx.

| Класс | Где | Критерий приёмки | Тест или отказ |
|---|---|---|---|
| `risk-storage` | `src/main/resources/db/migration/V2__payments.sql`: колонки `VARCHAR(32)`–`VARCHAR(4000)` и `NUMERIC(14, 2)` новых таблиц; `INSERT` и `UPDATE` новых JDBC-репозиториев; `adapter/persistence/JdbcInvoiceRepository.java:76` при правке смены статуса | AC-11 (ключ из 65 символов → `400`), AC-16 (`eventId` из 201 символа → `400`), AC-26 (`amount` сверх `NUMERIC(14, 2)` → `400`), AC-38 (`chargeId` из 201 символа → временная ошибка, не 500); `failure_reason` — не длиннее 9 + 200 символов, `payload` outbox — меньше 4000 по построению | `@Tag("risk-storage")` |
| `risk-input-cost` | новый `Pattern.compile` заголовка подписи; новая проверка `amount` (`new BigDecimal(`); `application/ScalarValidator.java:76` (`Instant.parse`) для `occurredAt` | AC-26: `"1E+20000000"` → `400` быстрее 1 с; AC-14: заголовок из 4000 символов → `401` быстрее 1 с; AC-16: `occurredAt` из 10 000 символов → `400` | `@Tag("risk-input-cost")` |
| `risk-order` | новые `ORDER BY seq`: платежи счёта, возвраты платежа, отбор сверки, партия outbox | AC-12, AC-27 (одинаковый `created_at` при стоящих часах), AC-30 (порядок `seq`) | `@Tag("risk-order")`; последний ключ — `seq … GENERATED BY DEFAULT AS IDENTITY` |
| `risk-race` | новые `SELECT … FOR UPDATE` строк `invoices` и `payments`; условные переходы `… AND status = 'PENDING'`; `refunded_amount = refunded_amount + …`, если так написано; методы сервисов, которые читают и пишут платёж или возврат через один репозиторий | AC-19, AC-28, AC-29, AC-37 | `@Tag("risk-race")` |
| `risk-atomicity` | новые `@Transactional`-шаги: создание и итог платежа (платёж, счёт, outbox, два события аудита), создание и итог возврата, обработка вебхука, отметка публикации; `application/InvoiceService.java:84`, `:94` (`pay`, `void`) | AC-36 | `@Tag("risk-atomicity")` |
| `risk-replay` | колонки `idempotency_key`, `UNIQUE (invoice_id, idempotency_key)`, `UNIQUE (payment_id, idempotency_key)`, ключ `payment_gateway_events`, `UNIQUE` у `seq`; поля `idempotencyKey` новых запросов, команд, портов и репозиториев | AC-10, AC-18, AC-25, AC-28, AC-29 | `@Tag("risk-replay")` |
| `risk-infra-errors` | `RestClient` адаптера шлюза; `adapter/web/ApiExceptionHandler.java:15`, `:18`, `:23`, `:28` и новые обработчики; новые `REFERENCES`, `UNIQUE`, `FOR UPDATE` | AC-6, AC-7 (шлюз недоступен → `202`), AC-38, AC-42 и проба обработчика `riskProbes` | `@Tag("risk-infra-errors")` |
| `risk-time` | `Clock` новых сервисов и конфигурации (`config/ServiceConfiguration.java:29`, `:35` при правке), свойства `Duration` | AC-14 (граница окна подписи), AC-20 (граница порога сверки), AC-39 | `@Tag("risk-time")` |
| `risk-money` | новая проверка `amount` (`BigDecimal`, `setScale(`); арифметика остатка и `refundedAmount` на `Money` | AC-23, AC-26 (остаток `"40.50"`), AC-28 | `@Tag("risk-money")` |
| `risk-state` | новые перечисления `PaymentStatus`, `RefundStatus` и сравнения статусов; `application/InvoiceService.java:89`, `:98`, `:129` | AC-11 (г, д), AC-13, AC-18 (`ALREADY_FINAL`), AC-26 (г), AC-37 | `@Tag("risk-state")` |
| `risk-volume` | новые списки без предела: платежи счёта, возвраты платежа | — | не применимо: ТЗ требует полный список без страниц, рост — единицы платежей на счёт и возвратов на платёж; строки в `risk-waivers.txt`; отбор сверки и партия outbox — с `LIMIT 100` |
| `risk-contract` | `application/InvoiceService.java:84`, `:94` (новый `409` у `pay` и `void`); `adapter/web/ApiExceptionHandler.java`; новый вид отказа в `BillingException` | AC-13, AC-34 | `@Tag("risk-contract")` |

Классы без следа в коде: последовательность операций — двойная оплата счёта невозможна ни ручной оплатой при платеже в
обработке, ни вторым платежом, ни повтором вебхука, ни сверкой (AC-13, AC-19, AC-29); возврат сверх суммы — ни
последовательно, ни параллельно (AC-26, AC-28); после возврата счёт остаётся `PAID`, и новый платёж по нему получает
`422 INVOICE_NOT_OPEN`; отказ шлюза оставляет счёт `OPEN`, новая попытка с другим ключом разрешена (AC-4). Чужой ресурс
— идентификации вызывающего в сервисе нет, как в базе; `accountId` платежа берётся из счёта, платёж возврата — из пути,
вебхук меняет только платёж с `id = merchantReference`, подлинность вебхука даёт подпись (AC-14). ПДн в логах — секрет
и подпись не пишутся никуда (AC-41); строка лога публикации содержит только идентификаторы, коды и суммы; данных карт в
сервисе нет.

## Проверки готовности

```bash
./gradlew gauntletFast
./gradlew mutationGate
python3 gauntlet/tools/risk_map.py
python3 gauntlet/tools/risk_map.py --metric --first <sha головы ветки на первом push>
git show <база>:src/main/resources/schema.sql | cmp - src/main/resources/db/migration/V1__baseline.sql
```

## Вне задачи

- Брокер сообщений: адаптер публикации пишет событие в лог (ТЗ).
- Валюты и налоги, частичная оплата счёта, 3-D Secure и сохранённые карты, повторная отправка вебхуков шлюзом (ТЗ).
- Несколько экземпляров сервиса: публикация outbox и фоновая сверка рассчитаны на один экземпляр. Доставка событий —
  «хотя бы один раз»: сбой между передачей порту и отметкой `published_at` повторит событие.
- Типы событий вебхука, кроме `charge.succeeded` и `charge.declined`, — `400 VALIDATION type`.
- Событие outbox при ручной оплате `pay` (решение 9).
- Счёт с `total` 0.00 (перерасход по цене 0.00) оплачивается через шлюз, как любой другой: особого правила ТЗ не задаёт.
- Проверка значений свойств (`max-attempts` меньше 1, отрицательные длительности, `stuck-after` меньше длительности
  цепочки вызовов) — значения задаёт эксплуатация.
- Срок хранения принятых событий вебхука и опубликованных строк outbox.
- Аутентификация собственных эндпоинтов сервиса — её нет, как в базе; вебхук защищён подписью.
- Пределы разбора у прежних эндпоинтов (`basePrice` и `overageUnitPrice` в `POST /api/plans`) — прежний долг.
- Реестр `docs/verified-docs.md` ведёт координатор.

## Источники

- Версии: `./gradlew dependencies --configuration runtimeClasspath` и `--configuration testRuntimeClasspath` в этой
  копии — spring-boot 4.0.7, spring-core/jdbc/tx/web/webmvc/test 7.0.8, h2 2.4.240, jackson-databind 3.1.4,
  HikariCP 7.0.2, tomcat-embed-core 11.0.22, junit-jupiter 6.0.3, mockito-core 5.20.0, assertj-core 3.27.7,
  awaitility 4.3.0; Java 21 — `build.gradle` (toolchain); Flyway 11.14.1 — `spring-boot-dependencies-4.0.7.pom`
  (`flyway.version`), отдельного модуля H2 в BOM нет.
- Стартер `spring-boot-starter-flyway` обслуживает встроенные и файловые БД; миграции `V<VERSION>__<NAME>.sql` лежат в
  `classpath:db/migration`; `spring.sql.init.mode=never` отключает скрипты —
  https://docs.spring.io/spring-boot/4.0.7/how-to/data-initialization.html
- Стартер тянет `spring-boot-flyway` с `flyway-core`; автоконфигурация —
  `org.springframework.boot.flyway.autoconfigure.FlywayAutoConfiguration`, умолчания `FlywayProperties`:
  `locations = classpath:db/migration`, `table = flyway_schema_history` — `spring-boot-starter-flyway-4.0.7.pom`,
  `spring-boot-flyway-4.0.7.pom`, `spring-boot-flyway-4.0.7-sources.jar`; в `spring-boot-autoconfigure-4.0.7` классов
  Flyway нет.
- Поддержка H2 в ядре Flyway — `flyway-core-11.14.1.jar`, `org.flywaydb.core.internal.database.h2.H2DatabaseType`
  (`META-INF/services/org.flywaydb.core.extensibility.Plugin`); служебная строка истории —
  `org.flywaydb.core.internal.database.h2.H2Database#getRawCreateScript`
  (`SELECT -1, NULL, '<< Flyway Schema History table created >>', 'TABLE', …`). Проверено прогоном на копии стенда с
  URL H2 из `application.properties`: строки истории `-1`/`NULL`, `1`, `2`, таблица `"public"."flyway_schema_history"`.
- Плейсхолдер с умолчанием `${name:default}`; имя переменной окружения для свойства — точки в `_`, дефисы удаляются,
  верхний регистр; `Duration` в свойствах — миллисекунды, ISO-8601 (`PT0.5S`) или `500ms` —
  https://docs.spring.io/spring-boot/4.0.7/reference/features/external-config.html
- `@Scheduled#fixedDelayString` и `#initialDelayString` принимают плейсхолдер и значение `java.time.Duration`
  (ISO-8601) или простой формат — https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/scheduling/annotation/Scheduled.html;
  `@EnableScheduling` — https://docs.spring.io/spring-framework/reference/7.0.8/integration/scheduling.html;
  автонастроенный `ThreadPoolTaskScheduler` — один поток —
  https://docs.spring.io/spring-boot/4.0.7/reference/features/task-execution-and-scheduling.html
- В режиме прокси вызов `@Transactional`-метода своего класса транзакцию не открывает —
  https://docs.spring.io/spring-framework/reference/7.0.8/data-access/transaction/declarative/annotations.html
- Откат на `RuntimeException` и `Error` —
  https://docs.spring.io/spring-framework/reference/7.0.8/data-access/transaction/declarative/rolling-back.html;
  `spring-tx-7.0.8-sources.jar`, `org.springframework.transaction.interceptor.DefaultTransactionAttribute#rollbackOn`.
- `JdbcClient.StatementSpec#update()` возвращает число изменённых строк —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/jdbc/core/simple/JdbcClient.StatementSpec.html
- Без своего `sql-error-codes.xml` ошибки JDBC переводит `SQLExceptionSubclassTranslator`: `SQLTimeoutException` →
  `QueryTimeoutException`, `SQLIntegrityConstraintViolationException` с SQLState 23505 → `DuplicateKeyException`,
  `SQLTransactionRollbackException` с 40001 → `CannotAcquireLockException` — `spring-jdbc-7.0.8-sources.jar`,
  `org.springframework.jdbc.support.SQLExceptionSubclassTranslator#doTranslate`,
  `org.springframework.jdbc.support.JdbcAccessor#getExceptionTranslator`.
- `QueryTimeoutException` и `ConcurrencyFailureException` наследуют `TransientDataAccessException`;
  `CannotAcquireLockException` → `PessimisticLockingFailureException` → `ConcurrencyFailureException` —
  `spring-tx-7.0.8-sources.jar`, пакет `org.springframework.dao`.
- H2: уровень изоляции сессии по умолчанию — READ COMMITTED — `h2-2.4.240-sources.jar`, `org.h2.engine.SessionLocal`
  (поле `isolationLevel`).
- H2: `UPDATE` и `DELETE` блокируют строку и перепроверяют условие на её последней версии, `SELECT … FOR UPDATE` —
  так же — `h2-2.4.240-sources.jar`, `org.h2.command.dml.DataChangeStatement#lockAndRecheckCondition`,
  `org.h2.command.query.Select#isConditionMetForUpdate`.
- H2: конфликт уникального ключа с зафиксированной строкой — 23505, с незафиксированной — 90131
  (`org.h2.mvstore.db.MVSecondaryIndex#checkUnique`); `org.h2.command.Command#executeUpdate` повторяет оператор при
  90131, пока не выйдет таймаут блокировки, затем — 50200 (`Command#filterConcurrentUpdate`); таймаут по умолчанию —
  2000 мс (`org.h2.engine.Constants#INITIAL_LOCK_TIMEOUT`); 50200 → `JdbcSQLTimeoutException`
  (`org.h2.message.DbException#getJdbcSQLException`) — `h2-2.4.240-sources.jar`. Проверено прогоном на копии стенда
  (первичный ключ `VARCHAR` и составной `UNIQUE`): фиксация чужой транзакции через 300 мс → `DuplicateKeyException`
  через 300 мс, откат → вставка проходит, удержание 3 с → `QueryTimeoutException` через 2000 мс; `SELECT … FOR UPDATE`
  на чужой блокировке → `QueryTimeoutException` через 2000 мс.
- `RestClient`: `retrieve()` по умолчанию бросает исключения на 4xx и 5xx, `exchange(ExchangeFunction)` отдаёт ответ
  функции, после неё ответ закрывается —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/web/client/RestClient.RequestHeadersSpec.html;
  ошибка ввода-вывода → `ResourceAccessException` — `spring-web-7.0.8-sources.jar`,
  `org.springframework.web.client.DefaultRestClient` (`createResourceAccessException`),
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/web/client/ResourceAccessException.html.
  Проверено на копии стенда против `HttpServer`: ответ `201` с телом читается, таймаут ответа → причина
  `HttpTimeoutException`, закрытый порт → `ConnectException`.
- `JdkClientHttpRequestFactory(HttpClient)` и `setReadTimeout(Duration)` (через `HttpRequest.Builder#timeout`) —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/http/client/JdkClientHttpRequestFactory.html;
  `HttpClient.Builder#connectTimeout(Duration)` —
  https://docs.oracle.com/en/java/javase/21/docs/api/java.net.http/java/net/http/HttpClient.Builder.html
- `@RequestBody(required = false)` передаёт `null`, когда тела нет —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/web/bind/annotation/RequestBody.html;
  `ByteArrayHttpMessageConverter` читает `byte[]` при любом типе содержимого —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/http/converter/ByteArrayHttpMessageConverter.html.
  Проверено на копии стенда: тело `{ "a" :  1 }` приходит байт в байт, запрос без тела — `null`.
- Jackson 3.1.4: `JacksonException` наследует `RuntimeException`; `DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES`
  выключен по умолчанию с 3.0 — `jackson-core-3.1.4-sources.jar`, `tools.jackson.core.JacksonException`;
  `jackson-databind-3.1.4-sources.jar`, `tools.jackson.databind.DeserializationFeature`.
- `Instant.parse` разбирает текст по `DateTimeFormatter.ISO_INSTANT` —
  https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/time/Instant.html#parse(java.lang.CharSequence)
- `Mac`: каждая реализация Java поддерживает `HmacSHA256` —
  https://docs.oracle.com/en/java/javase/21/docs/api/java.base/javax/crypto/Mac.html
- `MessageDigest.isEqual`: время сравнения зависит только от длины первого массива —
  https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/security/MessageDigest.html#isEqual(byte[],byte[])
- `HexFormat.of()` — без разделителя, нижний регистр —
  https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/util/HexFormat.html#of()
- `Thread.sleep(Duration)` — https://docs.oracle.com/en/java/javase/21/docs/api/java.base/java/lang/Thread.html#sleep(java.time.Duration)
- Заглушка шлюза — https://docs.oracle.com/en/java/javase/21/docs/api/jdk.httpserver/com/sun/net/httpserver/HttpServer.html
- Вектор подписи из «Данных примеров» посчитан при подготовке карточки двумя способами — `javax.crypto.Mac` с
  `HexFormat` на OpenJDK 21.0.13 и модулем `hmac` Python — с одним результатом.
- `@DynamicPropertySource` —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/test/context/DynamicPropertySource.html;
  `@MockitoSpyBean` —
  https://docs.spring.io/spring-framework/docs/7.0.8/javadoc-api/org/springframework/test/context/bean/override/mockito/MockitoSpyBean.html;
  `OutputCaptureExtension` — `spring-boot-test-4.0.7.jar`, `org.springframework.boot.test.system.OutputCaptureExtension`.
- Пробы `riskProbes`: бюджет запроса 2000 мс и значение `1E+20000000`, проба обработчика — `409` или `503` на
  `ConcurrencyFailureException` — `gauntlet/risks.md` («Пробы `riskProbes`», `risk-infra-errors`); карта рисков
  сравнивает с переименованиями (`git diff -M` в `gauntlet/tools/risk_map.py`), перенос `schema.sql` без правок новых
  триггеров не дал — проверено на копии стенда.
