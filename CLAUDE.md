# Flight Bot

Telegram-бот для мониторинга дешёвых авиабилетов через Travelpayouts API.

## Quick start

```bash
# Активировать venv
source venv/bin/activate

# Установить зависимости
pip install -r requirements.txt

# Скопировать .env.example → .env и заполнить токены
cp .env.example .env

# Запуск
python main.py
```

## Project structure

- `main.py` — точка входа, Telegram-хэндлеры (/start, /track, /now, /stop, /check), фоновый мониторинг
- `flight_api.py` — работа с Travelpayouts API (поиск рейсов, резолв городов, форматирование)
- `db.py` — SQLite-хранилище (watches + дедупликация sent_variants)
- `flight_bot.db` — файл БД (создаётся автоматически, не коммитить)

## Tech stack

- Python 3.9 (macOS system python)
- python-telegram-bot 21.6 (async, с job-queue/APScheduler)
- Travelpayouts API v2 (`/v2/prices/latest` для билетов, `/places2` для резолва городов)
- SQLite (WAL mode) для персистентного хранения

## Key conventions

- `from __future__ import annotations` — обязательно во всех .py файлах (Python 3.9 совместимость)
- `load_dotenv()` вызывается ДО импорта flight_api.py (токен читается при импорте модуля)
- Telegram-сообщения используют `ParseMode.MARKDOWN` (НЕ MARKDOWN_V2 — он требует экранирования спецсимволов)
- Фильтр длительности перелёта применяется только к прямым рейсам (transfers == 0), т.к. API возвращает полное время с пересадками

## Environment variables (.env)

- `TELEGRAM_TOKEN` — токен бота от @BotFather
- `TRAVELPAYOUTS_TOKEN` — API-токен Travelpayouts
- `CHAT_ID` — (опционально) chat_id для legacy рассылки

## Bot commands

- `/track` — диалог настройки мониторинга (город → город, даты, цена, длительность)
- `/now` — моментальная проверка по активному мониторингу
- `/stop` — остановить мониторинг
- `/check` — legacy разовая проверка MOW → BCN/MAD
- `/start` — приветствие и список команд

## Monitoring logic

- Фоновая задача `monitor_job` запускается каждые 30 минут
- Проверяет watches, у которых `last_checked_at` старше 5 часов
- Дедупликация: variant_key = origin|destination|date|price|airline|flight_number
- Автоэкспайр: если today > date_end, watch помечается как expired
