# Простой образ на базе официального Python slim
FROM python:3.12-slim

# Ускоряет вывод логов в docker logs и не пишет .pyc
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Сначала зависимости — чтобы кэш Docker не пересобирался при каждом изменении кода
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Сам код сервиса
COPY secretary.py .

# Каталог для персистентных данных: файл сессии Telethon (secretary_session.session)
# и база SQLite (secretary.db). Обязательно монтировать сюда volume при запуске,
# иначе при каждом пересоздании контейнера придётся заново авторизовываться в Telegram
# и потеряется вся история переписки.
RUN mkdir -p /app/data
WORKDIR /app/data
# Копируем скрипт так, чтобы рабочая директория при запуске была /app/data —
# именно там Telethon и sqlite3 создадут свои файлы (session/db)
ENV PYTHONPATH=/app

VOLUME ["/app/data"]

# Переменные окружения задаются при запуске контейнера (см. docker-compose.yml
# или флаги -e к docker run): TG_API_ID, TG_API_HASH, ANTHROPIC_API_KEY

ENTRYPOINT ["python", "/app/secretary.py"]
