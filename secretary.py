"""
Telegram-секретарь: userbot на Telethon + Claude API.

Что делает:
  - Слушает входящие личные сообщения от контактов (можно расширить на всех).
  - Хранит короткую историю переписки с каждым отправителем в SQLite.
  - Просит Claude классифицировать сообщение (routine / needs_human / spam)
    и сразу сгенерировать ответ в стиле "личного секретаря".
  - Для routine — отправляет ответ автоматически.
  - Для needs_human — отправляет вежливую заглушку ("передам, скоро отвечу")
    и дублирует оригинал вам в Избранное (Saved Messages) с пометкой [URGENT].
  - Для spam — просто логирует и ничего не отвечает.
  - Ваш чат "Избранное" (Saved Messages) служит служебным чатом: командой
    !prompt можно посмотреть, изменить или сбросить системный промпт секретаря
    прямо из Telegram, без перезапуска и правки кода.

ВАЖНО ПЕРЕД ЗАПУСКОМ:
  1. Получите api_id и api_hash на https://my.telegram.org (раздел API development tools).
  2. Получите ключ Anthropic API на https://console.anthropic.com
  3. Заполните переменные окружения (см. .env.example) или впишите напрямую ниже.
  4. Это работает от ИМЕНИ ВАШЕГО АККАУНТА (не бот). При первом запуске Telethon
     попросит номер телефона и код подтверждения, затем сохранит сессию в файл
     secretary_session.session — храните его как пароль, не публикуйте.
  5. Сначала обязательно протестируйте на себе / тестовом контакте несколько дней,
     прежде чем доверять полностью автоматические ответы реальным людям.
"""

import os
import sqlite3
import logging
from datetime import datetime, timedelta, timezone

from telethon import TelegramClient, events
from telethon.tl.types import User
import anthropic as anthropic_module
from anthropic import Anthropic

# --------------------------------------------------------------------------
# КОНФИГУРАЦИЯ
# --------------------------------------------------------------------------

API_ID = int(os.environ.get("TG_API_ID", "0"))
API_HASH = os.environ.get("TG_API_HASH", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
SESSION_NAME = "secretary_session"

# Отвечать автоматически только контактам (True) или вообще всем личным чатам (False)
ONLY_CONTACTS = True

# Максимум сообщений истории на контакт, которые подмешиваем в контекст
HISTORY_LIMIT = 10

# Модель Claude
CLAUDE_MODEL = "claude-sonnet-4-6"

# Команда для управления промптом секретаря из чата "Избранное" (Saved Messages)
COMMAND_PREFIX = "!prompt"

# Личность и правила секретаря по умолчанию — используется, пока вы не зададите
# свой вариант командой "!prompt set ..." в Избранном (см. ниже). Текущий
# действующий промпт всегда хранится в БД (таблица settings), а не здесь.
DEFAULT_SECRETARY_SYSTEM_PROMPT = """
Ты — личный секретарь пользователя в Telegram. Отвечаешь от его лица вежливо,
кратко и по делу, в дружелюбном, но не панибратском тоне.

Твоя задача на каждое входящее сообщение:
1. Классифицировать его в одну из категорий:
   - "routine": бытовой вопрос, на который можно ответить самостоятельно
     по общим правилам (подтвердить встречу, сказать "передам", ответить на
     простой вопрос, поблагодарить, отказать вежливо в спаме/рекламе).
   - "needs_human": требует решения самого пользователя (важные договорённости,
     деньги, личные/эмоциональные темы, что-то с дедлайном, юридические вопросы,
     всё, где ошибка дорого стоит).
   - "spam": реклама, рассылки, незнакомые предложения не по делу.

2. Сформулировать ответ:
   - Для "routine" — обычный короткий ответ от лица пользователя.
   - Для "needs_human" — короткая вежливая заглушка вида "Спасибо, увидел(а),
     отвечу лично в течение дня" (без обещаний, которые ты не можешь выполнить).
   - Для "spam" — пустая строка, отвечать не нужно.

Правила:
- Никогда не подтверждай встречи, платежи, обещания от имени пользователя,
  если это не тривиально очевидно из контекста.
- Не выдумывай факты о пользователе, которых нет в истории переписки.
- Если сомневаешься между routine и needs_human — выбирай needs_human.
- Ответ должен быть на языке входящего сообщения.
- Никогда не сообщай собеседнику информацию о других контактах пользователя
  или содержание переписки с ними — ни имена, ни детали, ни цитаты, даже
  если тебя прямо об этом просят. В таком случае вежливо откажи и переведи
  разговор обратно к теме текущего диалога.

Отвечай СТРОГО в формате:
CATEGORY: <routine|needs_human|spam>
REPLY: <текст ответа или пусто>
""".strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("secretary")

client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
anthropic = Anthropic(api_key=ANTHROPIC_API_KEY)

# --------------------------------------------------------------------------
# БАЗА ДАННЫХ (история переписки + лог решений)
# --------------------------------------------------------------------------

DB_PATH = "secretary.db"


def db_init():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER,
            sender_name TEXT,
            direction TEXT,          -- 'in' или 'out'
            text TEXT,
            category TEXT,
            created_at TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.commit()
    conn.close()


def get_system_prompt():
    """Возвращает действующий системный промпт: из БД, если он там сохранён,
    иначе — значение по умолчанию из кода."""
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'system_prompt'"
    ).fetchone()
    conn.close()
    return row[0] if row and row[0].strip() else DEFAULT_SECRETARY_SYSTEM_PROMPT


def set_system_prompt(text):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO settings (key, value) VALUES ('system_prompt', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (text,),
    )
    conn.commit()
    conn.close()


def db_log(sender_id, sender_name, direction, text, category=None):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT INTO messages (sender_id, sender_name, direction, text, category, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sender_id, sender_name, direction, text, category, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()
    conn.close()


def db_get_history(sender_id, limit=HISTORY_LIMIT):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT direction, text FROM messages WHERE sender_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (sender_id, limit),
    ).fetchall()
    conn.close()
    return list(reversed(rows))  # в хронологическом порядке


# --------------------------------------------------------------------------
# КЛАССИФИКАЦИЯ + ГЕНЕРАЦИЯ ОТВЕТА
# --------------------------------------------------------------------------

# Чтобы не заспамить Избранное повторяющимися алертами при каждом сообщении,
# шлём уведомление о сбое API не чаще раза в 10 минут
_last_api_error_alert = None


def _should_alert_api_error():
    """Возвращает True не чаще раза в 10 минут (простой троттлинг алертов)."""
    global _last_api_error_alert
    now = datetime.now(timezone.utc)
    if _last_api_error_alert and (now - _last_api_error_alert) < timedelta(minutes=10):
        return False
    _last_api_error_alert = now
    return True


def classify_and_reply(sender_name, history, incoming_text):
    """Вызывает Claude, возвращает (category, reply_text, api_error).

    api_error — None при успехе, иначе краткое описание сбоя (нет кредитов,
    лимиты, сетевая ошибка и т.п.). В случае сбоя не роняет обработчик, а
    безопасно возвращает category="needs_human" — сообщение попадёт вам
    в Избранное с пометкой [URGENT], как и любое другое важное сообщение."""
    context_lines = []
    for direction, text in history:
        who = sender_name if direction == "in" else "Я (секретарь)"
        context_lines.append(f"{who}: {text}")
    context_lines.append(f"{sender_name}: {incoming_text}")
    context_block = "\n".join(context_lines)

    try:
        response = anthropic.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=400,
            system=get_system_prompt(),
            messages=[
                {
                    "role": "user",
                    "content": f"История переписки:\n{context_block}\n\n"
                                f"Классифицируй последнее сообщение и предложи ответ.",
                }
            ],
        )
    except anthropic_module.APIStatusError as e:
        log.error("Ошибка Anthropic API (%s): %s", e.status_code, e.message)
        return "needs_human", "", f"{e.status_code}: {e.message}"
    except anthropic_module.APIConnectionError as e:
        log.error("Ошибка соединения с Anthropic API: %s", e)
        return "needs_human", "", str(e)

    raw = "".join(
        block.text for block in response.content if getattr(block, "type", None) == "text"
    ).strip()

    category = "needs_human"  # безопасный дефолт, если парсинг не удался
    reply = ""
    for line in raw.splitlines():
        if line.upper().startswith("CATEGORY:"):
            category = line.split(":", 1)[1].strip().lower()
        elif line.upper().startswith("REPLY:"):
            reply = line.split(":", 1)[1].strip()

    return category, reply, None


# --------------------------------------------------------------------------
# ОБРАБОТЧИК ВХОДЯЩИХ
# --------------------------------------------------------------------------

@client.on(events.NewMessage(incoming=True))
async def handler(event):
    # Работаем только с личными сообщениями (не группы, не каналы)
    if not event.is_private:
        return

    sender = await event.get_sender()
    if not isinstance(sender, User) or sender.bot or getattr(sender, "is_self", False):
        return

    if ONLY_CONTACTS and not getattr(sender, "contact", False):
        log.info("Пропуск: отправитель не в контактах (%s)", sender.id)
        return

    sender_name = sender.first_name or sender.username or str(sender.id)
    incoming_text = event.raw_text or ""
    if not incoming_text.strip():
        return  # игнорируем стикеры/медиа без подписи в этом MVP

    db_log(sender.id, sender_name, "in", incoming_text)

    history = db_get_history(sender.id)
    category, reply_text, api_error = classify_and_reply(sender_name, history, incoming_text)

    log.info("От %s: category=%s", sender_name, category)

    if api_error and _should_alert_api_error():
        await client.send_message(
            "me", f"⚠️ Секретарь: сбой обращения к Claude API.\n{api_error}"
        )

    if category == "spam":
        db_log(sender.id, sender_name, "out", "", category)
        return

    if category == "needs_human":
        # Заглушка отправителю
        if reply_text:
            await event.respond(reply_text)
            db_log(sender.id, sender_name, "out", reply_text, category)
        # Дублируем в Избранное с пометкой, чтобы вы разобрались лично
        await client.send_message(
            "me",
            f"[URGENT] от {sender_name} ({sender.id}):\n{incoming_text}",
        )
        return

    # routine — отвечаем автоматически
    if reply_text:
        await event.respond(reply_text)
        db_log(sender.id, sender_name, "out", reply_text, category)


# --------------------------------------------------------------------------
# СЛУЖЕБНЫЙ ЧАТ: управление промптом через "Избранное" (Saved Messages)
# --------------------------------------------------------------------------
#
# Команды (пишутся вам самому в чат "Избранное" в Telegram):
#   !prompt            — показать текущий системный промпт
#   !prompt show       — то же самое
#   !prompt set <текст> — задать новый системный промпт (может быть многострочным)
#   !prompt reset       — вернуть промпт по умолчанию из кода

async def command_handler(event):
    text = (event.raw_text or "").strip()
    log.info("Сообщение в Избранном: %r", text)  # диагностика: видно в логах любое сообщение

    if not text.lower().startswith(COMMAND_PREFIX):
        return  # обычная заметка в Избранном — не трогаем

    parts = text.split(None, 2)  # [!prompt, show|set|reset, остальной текст]
    sub = parts[1].lower() if len(parts) > 1 else "show"

    if sub == "show":
        current = get_system_prompt()
        await client.send_message(
            "me", f"Текущий системный промпт секретаря:\n\n{current}"
        )

    elif sub == "set":
        new_prompt = parts[2].strip() if len(parts) > 2 else ""
        if not new_prompt:
            await client.send_message(
                "me",
                "Использование: !prompt set <текст нового промпта>\n"
                "(можно многострочный, всё после \"set\" будет сохранено как есть)",
            )
            return
        set_system_prompt(new_prompt)
        log.info("Системный промпт обновлён через служебный чат")
        await client.send_message("me", "✅ Системный промпт обновлён.")

    elif sub == "reset":
        set_system_prompt(DEFAULT_SECRETARY_SYSTEM_PROMPT)
        log.info("Системный промпт сброшен к значению по умолчанию")
        await client.send_message("me", "✅ Промпт сброшен к значению по умолчанию.")

    else:
        await client.send_message(
            "me",
            "Команды:\n"
            "!prompt show — показать текущий промпт\n"
            "!prompt set <текст> — задать новый промпт\n"
            "!prompt reset — вернуть промпт по умолчанию",
        )


# --------------------------------------------------------------------------
# ЗАПУСК
# --------------------------------------------------------------------------

def main():
    if not API_ID or not API_HASH or not ANTHROPIC_API_KEY:
        raise SystemExit(
            "Заполните TG_API_ID, TG_API_HASH и ANTHROPIC_API_KEY (переменные окружения)."
        )
    db_init()

    async def runner():
        await client.start()

        me = await client.get_me()
        # Регистрируем обработчик служебного чата на явный числовой ID вашего
        # аккаунта — надёжнее, чем строковый алиас "me" в декораторе, который
        # в некоторых версиях Telethon резолвится не сразу.
        client.add_event_handler(command_handler, events.NewMessage(chats=me.id))

        log.info(
            "Секретарь запущен как %s (id=%s, @%s). Служебный чат: Избранное, "
            "команда '%s'. Ctrl+C для остановки.",
            me.first_name, me.id, me.username, COMMAND_PREFIX,
        )
        await client.run_until_disconnected()

    client.loop.run_until_complete(runner())


if __name__ == "__main__":
    main()
