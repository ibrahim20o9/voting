# Школьное голосование

Flask-приложение для школьных выборов. Botkeep запускает его через Gunicorn, Supabase PostgreSQL хранит голоса, а локально без `DATABASE_URL` используется SQLite.

## Роли

- **Главный администратор:** общие итоги и подробный список с именем, фамилией, классом, выбором, IP и временем.
- **Псевдоадминистратор:** только сводка, управление кандидатами и сроком. Поимённые голоса и IP ему недоступны.

Форма сообщает, что сайт автоматически использует IP и что подробные записи доступны директору. Ученикам не нужно вводить IP вручную.

## Импорт в Botkeep

В Chrome открой `https://botkeep.cloud/app`. В Botkeep выбери импорт проекта из ZIP и загрузи архив. Проектные файлы находятся в корне архива, без дополнительной папки. В Botkeep также можно подключить GitHub: владелец выбирает нужный репозиторий и сам разрешает установку Botkeep GitHub App. Пароль GitHub никому не передавай.

После импорта настрой:

- Runtime: Python 3.12 или доступная совместимая версия.
- Start command: `gunicorn app:app --bind 0.0.0.0:$SERVER_PORT`
- HTTP domain, направленный на порт приложения.

Botkeep требует, чтобы HTTP-приложение слушало `0.0.0.0` и `SERVER_PORT`. Подробности: [Hosting guide](https://botkeep.cloud/docs/hosting) и [Deploy from a ZIP archive](https://botkeep.cloud/docs/zip).

## Переменные Botkeep

Добавь значения в Botkeep Environment. Не коммить `.env` и не отправляй пароли в чат.

- `DATABASE_URL` — Supabase Transaction pooler URL, обычно порт `6543`, с SSL. Psycopg отключает prepared statements.
- `SECRET_KEY` и `IP_HASH_SECRET` — два разных длинных случайных секрета.
- `DIRECTOR_USERNAME`, `DIRECTOR_PASSWORD` — новые учётные данные директора.
- `PSEUDO_ADMIN_USERNAME`, `PSEUDO_ADMIN_PASSWORD` — отдельные учётные данные псевдоадминистратора.
- `CANDIDATES` — начальные кандидаты, разделённые запятыми.
- `GEOLITE2_PATH` — укажи только если файл GeoLite2 лежит не рядом с `app.py`.

Возьми строку базы в Supabase **Connect → Transaction pooler**. Приложение использует закрытую схему `voting_private`; не добавляй её в Exposed schemas. Инструкции: [Supabase database connections](https://supabase.com/docs/guides/database/connecting-to-postgres) и [Data API security](https://supabase.com/docs/guides/api/securing-your-api).

## IP и проверка перед выборами

Сайт автоматически получает IP, проверяет страну, сохраняет IP для директора и блокирует второй голос с того же IP. Также он блокирует повторное сочетание имени, фамилии и класса. Это ограничение снижает число повторов, но не подтверждает личность ученика: смена SIM или VPN может дать другой IP, а общий IP может помешать двум людям проголосовать.

Для определения страны нужен `GeoLite2-Country.mmdb`, полученный отдельно; он не входит в архив. Если база отсутствует, голос не принимается. До начала голосования нужно уточнить у Botkeep, какой доверенный адрес или proxy header передаёт IP посетителя. Их открытая инструкция описывает порт и домен, но не способ получения клиентского IP. Не включай `TRUSTED_PROXY_COUNT` и не доверяй входящему `X-Forwarded-For`, пока Botkeep не подтвердит точную настройку: иначе IP-проверка может либо блокировать всех, либо принимать подменённые значения.

## Локальный запуск

Python 3.12 или новее:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python app.py
```

Для отправки голосов положи `GeoLite2-Country.mmdb` рядом с `app.py`. Для Botkeep запускай Gunicorn командой выше.
