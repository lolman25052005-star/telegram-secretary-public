# Staging: отдельный VPS

На 11 сентября 2026 года отдельный VPS создан и проверен через SSH под
`secretary-staging` с закреплённым серверным ключом: UID/GID 1001, только собственная
группа, rootless Docker 29.8.0, Compose 5.5.1, cgroup v2/systemd и контроллеры
CPU/cpuset/io/memory/pids. Системные Docker/socket/containerd отключены масками;
пользовательский Docker и lingering работают. Базовая сборка `e538bee` доставлена
из успешного CI run `34635972812`, запущена и имеет healthy polling. Проверены
действующие ограничения ресурсов, сохранение SQLite/медиа и один искусственный
AI-анализ с передачей решения владельцу и подписью. Business-переписка и новые
изменения этой ветки проверяются отдельно. Production не изменяется.

Первоначальная настройка cloud-init завершилась ошибками создания пользователя и
зависимых действий. Пользователь выполнил проверенное восстановление; отдельная
проверка восстановленного состояния успешно подтвердила доступ и runtime. История
ошибок cloud-init сохранена: её нельзя очищать или считать обычным успешным first boot.

## Сервер и доступ

Создан отдельный Vultr Cloud Compute во Frankfurt: Ubuntu 24.04 LTS x64,
1 vCPU, 2 GB RAM, 55 GB SSD и публичный IPv4. Этот размер ещё не проверен
нагрузочным тестом бота.

Автоматизация подключается только как `secretary-staging` отдельным SSH-ключом.
У пользователя нет sudo и членства в rootful docker group. Начальную установку
системных пакетов делает cloud-init при создании нового VPS; Codex не входит как root.
До первого SSH сравнить SHA256 fingerprint серверного Ed25519 host key через
Vultr View Console (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`). Не отключать
StrictHostKeyChecking. Не использовать production SSH-ключ.

Rootless Docker установлен для этого пользователя. Перед запуском повторно проверить
`docker --context rootless info --format '{{json .SecurityOptions}}'` (есть rootless),
`id` (только собственная группа), `systemctl --user is-active docker`. Установка rootless
и доступность контроллеров памяти/CPU подтверждены на самом сервере; после старта
контейнера проверить фактически применённые ограничения. Один публичный
входящий сервис — SSH; бот использует исходящий HTTPS, входящие порты ему не нужны.

Основания: [Docker rootless](https://docs.docker.com/engine/security/rootless/),
[Ubuntu](https://docs.docker.com/engine/install/ubuntu/),
[Vultr cloud-init](https://docs.vultr.com/how-to-deploy-a-vultr-server-with-cloudinit-userdata).

## Тестовые ресурсы

Пользователь создал отдельного staging-бота `@Secretar_private_bot`. Его токен,
отдельный API-ключ и пустая база настраиваются отдельно от доставки образа. Локальный dev-бот
и production сохраняют свои ключи и данные. Один токен нельзя одновременно запускать
в двух polling-процессах. Не подключать staging-бота к рабочим Business-перепискам.

В каталоге пользователя вне репозитория создать `~/.config/secretary-staging/secrets`
с правами 0700. Внутри — файлы `telegram_bot_token` и `openai_api_key`, каждый содержит
только соответствующий staging-секрет. Вводить их непосредственно в защищённый
редактор/секрет-хранилище; не вставлять в команды, историю shell, PR или чат.

Для файловых Compose secrets применяется bind mount; `uid/gid/mode` из YAML
не меняют права исходного файла. Контейнер UID10001 должен читать файлы, поэтому
на rootless-хосте файлы имеют 0444, а содержащий их каталог — строго 0700 и принадлежит
`secretary-staging`. Другим пользователям хоста закрыт проход в каталог. Не размещать
такие файлы в общем/открытом каталоге. Эти условия проверяются до старта.
См. [Compose secrets](https://docs.docker.com/reference/compose-file/services/#secrets).

Отдельный файл `~/.config/secretary-staging/compose.env` (0600) содержит только
несекретные параметры, без токенов:

```dotenv
SECRETARY_IMAGE=sha256:REPLACE_WITH_VERIFIED_LOCAL_IMAGE_ID
STAGING_BOT_ID=REPLACE_WITH_SEPARATE_STAGING_BOT_ID
STAGING_SECRETS_DIR=/home/secretary-staging/.config/secretary-staging/secrets
```

Сверить STAGING_BOT_ID с созданным staging-ботом до установки. Приложение отвергает
токен с другим ID. Эта проверка защищает от ошибочного выбора токена, но не заменяет
раздельное хранение ключей. Для staging/production приложение не загружает `.env`.

## Образ и первый запуск

Dockerfile содержит закреплённый digest официального Python-образа. CI собирает
образ и проверяет UID10001, чтение тестовых секретов, запрет записи в код, работу SQLite
и сохранение данных между двумя контейнерами. Сеть во время контейнерных проверок
отключена. Реальные Telegram/OpenAI вызовы в CI отсутствуют.

Workflow сохраняет проверенный runtime image как Actions artifact вместе с точным
Compose и manifest с SHA256, после тестов и проверки секретов. Первый полный
export/upload/download/load проверен для базовой сборки. Docker с classic store
и containerd могут показывать разные ID одной сборки: конфигурации и OCI-манифеста.
Их связь проверяется по содержимому исходного архива. Порядок доставки и сверки
происхождения: [ARTIFACT_DELIVERY.md](ARTIFACT_DELIVERY.md).
Нельзя подменять этот образ повторной сборкой: она не является тем же артефактом.

Ниже команды выполняются только после проверки сервера и загрузки согласованного
образа. При каждом вызове Compose явно задавать `--context rootless`,
`--project-name secretary-staging`, `--env-file` и `-f`. Стабильное имя проекта
сохраняет тот же именованный том при переходе между каталогами релизов; отдельный
несекретный compose.env исключает случайное чтение dev `.env`. Не выводить развёрнутую
конфигурацию. Команды ниже выполняются из каталога выбранного проверенного релиза.

```sh
docker --context rootless compose --project-name secretary-staging --env-file ~/.config/secretary-staging/compose.env -f compose.staging.yml config --quiet
docker --context rootless compose --project-name secretary-staging --env-file ~/.config/secretary-staging/compose.env -f compose.staging.yml run --rm --no-deps bot python scripts/provision_owner.py --owner-user-id YOUR_TELEGRAM_USER_ID
docker --context rootless compose --project-name secretary-staging --env-file ~/.config/secretary-staging/compose.env -f compose.staging.yml up -d --wait --wait-timeout 180
docker --context rootless compose --project-name secretary-staging --env-file ~/.config/secretary-staging/compose.env -f compose.staging.yml ps
```

Назначение владельца происходит локально до `/start`, принимает положительный числовой
Telegram user ID и никогда не заменяет уже назначенного владельца. Повтор с тем же ID
безопасен. Затем владелец лично отправляет staging-боту `/start`, `/menu`, `/status`
и `/testnotify`. Business/AI проверяются отдельно на синтетической переписке.

Контейнер запускается без root, с read-only кодом, снятыми capabilities и без
опубликованных портов. SQLite и медиа хранятся в отдельном именованном томе.
Не выполнять `down --volumes` и `volume prune` для staging. Такие операции в CI
ограничены отдельным случайным проектом с одноразовыми синтетическими данными.

## Состояние и обновления

Healthcheck требует свежие маркеры успешного Telegram get_updates и проверки
компонентов: подтверждённой записи в БД, продвижения очередей и готовности
включённого мини-приложения. Новые запросы к Telegram или AI не выполняются.
После 120 секунд маркеры просрочены; Docker дополнительно применяет interval/retries.
Отдельная HTTPS-проверка и границы проверки описаны в
`../RELEASE_INFRASTRUCTURE_REVIEW.md`. Статус unhealthy сам по себе не перезапускает
контейнер; restart policy действует на завершившийся процесс.

Текст сообщений и имена отправителей не выводятся явными print в обработчике.
Логи могут содержать диагностические данные: их нельзя публиковать целиком;
просматривать с маскированием. Размер Docker-логов ограничен ротацией.

До обновлений выполнить единую процедуру `docs/DEPLOYMENT_AND_ROLLBACK.md`: остановить записывающие процессы, создать снимки всех SQLite через `scripts/backup.py`, архивировать остальные файлы тома и медиа, проверить SHA-256 и восстановление во временной папке. Сохранить предыдущий образ и compose.env без токенов;
откат переключает image digest на предыдущий и запускает Compose без удаления тома.
Изменений схемы messages в этой подготовке нет. Миграции требуют отдельного плана
восстановления; простой откат образа не гарантирует совместимость базы.

Production pipeline пока отсутствует. Его включение требует результата staging,
проверенного backup/restore, доставки того же immutable образа и отдельного разрешения
на production deployment. SSH-ключи и ключи приложений в GitHub Actions сейчас не нужны.

## Проверенное обновление 11 сентября 2026

Сборка `66baccbeeaf67901eedeb53d059c1fd4498976a5` установлена на staging в 20:35 UTC. Оба запуска CI прошли Windows/Linux тесты, проверку секретов и контейнера. На VPS проверены исходный артефакт, связь OCI-манифеста и конфигурации, ограничения контейнера и сохранение данных. Перед обновлением резервная копия SQLite и медиа прошла восстановление в отдельный временный том. После обновления polling healthy, перезапусков и OOM нет.

Это подтверждает доставку и работоспособность процесса с контролем автоответов. Возможность Business у тестового бота пока выключена; приёмка реального диалога, уведомлений владельцу и следующих функций ещё не выполнена. Последующие обновления требуют свежей копии и проверок именно нового образа. Production не изменялся.
