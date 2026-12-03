# HTTPS-стенд «Билет дня»

## Запуск на VPS

Нужны Linux, Docker Compose v2, домен с DNS-записью на VPS и входящие TCP-порты 80 и 443. Caddy выпускает сертификат и перенаправляет HTTP на HTTPS. Compose публикует только порты прокси. [Caddy Automatic HTTPS](https://caddyserver.com/docs/automatic-https) · [Docker Compose merge](https://docs.docker.com/reference/compose-file/merge/)

Из корня репозитория создайте приватный файл окружения и заполните значения для тестового бота и модели. Согласуйте `POSTGRES_PASSWORD` со строкой `DATABASE_URL`. Для пароля с буквами и цифрами подойдёт `openssl rand -hex 32`. `MINI_APP_URL` должен содержать HTTPS-адрес на домене `BILET_DOMAIN` с суффиксом `/app/`.

```sh
umask 077
cp deploy/env.example .env.deploy
chmod 600 .env.deploy
```

Для команд ниже определите функцию в текущем shell.

```sh
stack() {
    docker compose --env-file .env.deploy -f compose.yaml -f compose.deploy.yaml "$@"
}
stack up -d --build
stack ps --all
stack exec -T worker python -m app.operations init-ledger
```

Сервис `migrate` применяет схему до запуска API и воркера. Проверьте `https://<домен>/health` и `https://<домен>/app/`. Зарегистрируйте webhook тестового бота, подставив домен. Команда вызывается один раз для каждого адреса webhook. [Telegram Bot API](https://core.telegram.org/bots/api#setwebhook)

```sh
stack exec -T api python -m app.telegram https://study.example.org/telegram/webhook
```

После обновления с миграцией `010_telegram_send_limits` повторно зарегистрируйте существующий webhook. Подписка на `my_chat_member` восстанавливает доставку при разблокировке бота или его возвращении в группу.

После миграции `011_telegram_membership` повторите регистрацию webhook для подписки на `chat_member`. Бот должен быть администратором группы для получения этих событий. Один раз сверьте ранее подключённых участников с Telegram.

```sh
stack exec -T worker python -m app.telegram.membership
```

Сверка выводит число проверенных, исключённых и участников с неподтверждённым статусом. Повторите её после восстановления доступа бота к группе или устранения ошибок Telegram.

Затем добавьте бота администратором в тестовую группу, выполните `/bind`, откройте `/app` в личке и создайте тестовый курс. Секреты хранятся в `.env.deploy` с ограниченным доступом.

## Данные и наблюдаемость

- `/delete_me` выдаёт персональное подтверждение на 10 минут. Удаление убирает аккаунт, сессии, личные задания, ответы, жалобы, состояние повторов и псевдоним из сохранённого рейтинга. Уже отправленные сообщения остаются в Telegram.
- Воркер очищает ответы и свободный текст разбора по достижении 7 дней после экзамена по часовому поясу курса. Баллы и агрегаты хранятся до удаления курса через 30 дней. Организатор может удалить курс раньше из Mini App. Временные оригиналы ограничены 24 часами.
- `operation_errors` хранит внутренний ID задания, код ошибки и время до 7 дней. Для stdout/stderr долгоживущих контейнеров Compose использует драйвер Docker `none`. Вывод миграции доступен через `stack logs migrate`.

```sh
stack exec -T worker python -m app.operations metrics
```

`acknowledgement_p95_ms` и `grade_delivery_p95_ms` измеряются от приёма ответа до первого успешного вызова Telegram для подтверждения и оценки. Отчёт также включает объём выборки, возраст готовой очереди, ошибки провайдеров и недоставки за последние 7 дней. `null` означает, что успешных измерений за это окно ещё нет.

## Резервное копирование

На VPS с проектом в `/opt/bilet-dnya` установите таймеры systemd. Копия создаётся ежедневно в 03:00 по Новосибирску. Ежечасная очистка удаляет копии старше 7 дней. Для другой директории поправьте `WorkingDirectory` в обоих сервисах. [PostgreSQL pg_dump](https://www.postgresql.org/docs/17/app-pgdump.html)

```sh
sudo install -m 0644 deploy/systemd/bilet-backup* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now bilet-backup.timer bilet-backup-prune.timer
sudo systemctl start bilet-backup.service
systemctl list-timers 'bilet-backup*'
```

Сервис сохраняет дамп PostgreSQL в `data/backups/bilet-<UTC>.backup/db.dump` и записывает ID моделей в `settings.json`. Для отдельного диска добавьте `BILET_BACKUP_DIR` в окружение обоих сервисов. При настройке вручную запланируйте `sh deploy/backup.sh` ежедневно и `sh deploy/backup.sh --prune` ежечасно.

Том `privacy_ledger` хранится отдельно от PostgreSQL. В журнал попадают подтверждённые удаления учётных записей и курсы, удалённые организатором. Том подключён к воркеру и к API. Если журнал недоступен, API не удаляет курс и отвечает `503`. Повреждённый журнал не останавливает ежечасную очистку данных, но восстановление без него не выполняется. Для восстановления на другом сервере сохраните актуальную SQLite-копию журнала в защищённом хранилище отдельно от дампа. SQLite создаёт согласованную копию во время работы по следующей команде. Ограничьте доступ к журналу и дампу владельцем стенда.

```sh
umask 077
mkdir -p data
stack exec -T worker python -c 'import os, sqlite3; db=sqlite3.connect(os.environ["PRIVACY_LEDGER_PATH"]); dst=sqlite3.connect("/srv/bilet/privacy/ledger-copy.sqlite3"); db.backup(dst); dst.close(); db.close()'
stack cp worker:/srv/bilet/privacy/ledger-copy.sqlite3 ./data/ledger-copy.sqlite3
chmod 600 ./data/ledger-copy.sqlite3
stack exec -T worker rm -f /srv/bilet/privacy/ledger-copy.sqlite3
```

## Восстановление

Используйте архив за последние 7 дней и актуальный журнал удалений. Скрипт проверяет дату создания в заголовке дампа в UTC. При переносе на другой VPS сначала восстановите журнал в том `privacy_ledger` по пути `/srv/bilet/privacy/deletions.sqlite3` с правами записи пользователя воркера. На том же VPS команда использует существующий том.

После запуска PostgreSQL и сборки образа выполните из корня репозитория команду с путём к своему архиву и свободным именем БД.

```sh
sh deploy/restore.sh data/backups/bilet-20261127T030000Z.backup bilet_restore
```

Скрипт создаёт новую БД, загружает дамп, применяет миграции и повторно выполняет подтверждённые удаления учётных записей и курсов. Он погашает старые сессии и задания доставки из бэкапа. Незавершённые проверки ответов и апелляций продолжатся без автоматического сообщения. Студенты могут посмотреть оценки в Mini App. Затем скрипт сверяет участников с Telegram и закрывает доступ тем, кто покинул группу после создания дампа. Для сверки нужен `TELEGRAM_BOT_TOKEN`. Для переключения на проверенную БД остановите API, воркер и прокси, повторите финальный прогон журнала и сверку и поменяйте имя БД в `POSTGRES_DB` и `DATABASE_URL` файла `.env.deploy`.

С миграцией `013_privacy_ledger_binding` база хранит идентификатор журнала удалений, с которым работает воркер, и дамп переносит его. Восстановление отказывается работать с другим журналом, в том числе с пустым журналом после `init-ledger` на новом сервере. Так удалённые после дампа данные не вернутся, если журнал забыли перенести. Дампы, созданные до этой миграции, идентификатора не содержат. Их восстанавливайте с `BILET_ALLOW_UNBOUND_LEDGER=1 sh deploy/restore.sh …` и добавляйте `--allow-unbound-ledger` к финальному прогону, только если журнал тот же, что работал при создании дампа. Если журнал утрачен, скрипт остановится на прогоне журнала. Восстановить такой дамп можно лишь осознанно: удалите строку из `privacy_ledger_binding` в восстановленной БД, затем вручную выполните прогон с `--allow-unbound-ledger` и сверку участников. Удаления, сделанные после дампа, тогда не повторятся.

Если проверенная БД ждала переключения семь дней или дольше, восстановите свежий архив. Журнал удалений может уже не покрывать весь период ожидания.

```sh
stack stop proxy api worker
stack run --rm --no-deps -T worker python -m app.operations replay-restored --database-name bilet_restore
stack run --rm --no-deps -T worker python -m app.telegram.membership --database-name bilet_restore
# Обновите POSTGRES_DB и DATABASE_URL в .env.deploy.
stack up -d
```
