"""
Telegram-бот: мониторинг дешёвых рейсов с per-user /track диалогом.

Запуск:  python main.py
Команды: /start  — приветствие
         /check  — разовая проверка (legacy: Москва → Барселона/Мадрид)
         /track  — настройка непрерывного мониторинга
         /stop   — остановка мониторинга
"""

from __future__ import annotations

from dotenv import load_dotenv
load_dotenv()

import asyncio
import logging
import os
from datetime import datetime, timedelta

import pytz
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    ConversationHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from db import (
    expire_watch,
    get_active_watch,
    get_due_watches,
    init_db,
    is_variant_sent,
    mark_variant_sent,
    stop_watch,
    update_last_checked,
    upsert_watch,
)
from flight_api import (
    format_flight_message,
    format_monitor_notification,
    get_cheap_flights,
    make_variant_key,
    resolve_city,
)

logging.basicConfig(
    format="%(asctime)s │ %(levelname)-8s │ %(name)s │ %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN: str = os.environ["TELEGRAM_TOKEN"]
CHAT_ID: str | None = os.getenv("CHAT_ID")

ORIGIN = "MOW"
DESTINATIONS = {
    "BCN": "Барселона",
    "MAD": "Мадрид",
}

MOSCOW_TZ = pytz.timezone("Europe/Moscow")

MONITOR_INTERVAL_SECONDS = 30 * 60  # 30 минут
MONITOR_DELAY_HOURS = 5.0


# ── /track ConversationHandler states ────────────────────────────────────────

(
    TRACK_FROM_CITY,
    TRACK_FROM_PICK,
    TRACK_FROM_CITY2,
    TRACK_FROM_PICK2,
    TRACK_TO_CITY,
    TRACK_TO_PICK,
    TRACK_TO_CITY2,
    TRACK_TO_PICK2,
    TRACK_DATE_START,
    TRACK_DATE_END,
    TRACK_MAX_PRICE,
    TRACK_MAX_DURATION,
) = range(12)


async def cmd_track(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("🗺 Откуда летим? Введите название города:")
    return TRACK_FROM_CITY


async def track_from_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.message.text.strip()
    candidates = await asyncio.to_thread(resolve_city, query)

    if not candidates:
        await update.message.reply_text(
            "❌ Город не найден. Попробуйте другое написание (например, на английском):"
        )
        return TRACK_FROM_CITY

    if len(candidates) == 1:
        c = candidates[0]
        context.user_data["from_code"] = c["code"]
        context.user_data["from_name"] = c["name"]
        await update.message.reply_text(
            f"✅ {c['name']} ({c['code']}, {c['country']})\n\n"
            "➕ Второй город отправления? (или `-` чтобы пропустить):"
        )
        return TRACK_FROM_CITY2

    context.user_data["from_candidates"] = candidates
    lines = ["Найдено несколько вариантов, выберите номер:"]
    for i, c in enumerate(candidates, 1):
        lines.append(f"  {i}. {c['name']} ({c['code']}, {c['country']})")
    await update.message.reply_text("\n".join(lines))
    return TRACK_FROM_PICK


async def track_from_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    candidates = context.user_data.get("from_candidates", [])
    try:
        idx = int(update.message.text.strip()) - 1
        c = candidates[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"Введите число от 1 до {len(candidates)}:")
        return TRACK_FROM_PICK

    context.user_data["from_code"] = c["code"]
    context.user_data["from_name"] = c["name"]
    await update.message.reply_text(
        f"✅ {c['name']} ({c['code']})\n\n"
        "➕ Второй город отправления? (или `-` чтобы пропустить):"
    )
    return TRACK_FROM_CITY2


async def track_from_city2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == "-":
        await update.message.reply_text("🗺 Куда летим? Введите город:")
        return TRACK_TO_CITY

    candidates = await asyncio.to_thread(resolve_city, text)
    if not candidates:
        await update.message.reply_text(
            "❌ Город не найден. Попробуйте другое написание или `-` чтобы пропустить:"
        )
        return TRACK_FROM_CITY2

    if len(candidates) == 1:
        c = candidates[0]
        context.user_data["from_code2"] = c["code"]
        context.user_data["from_name2"] = c["name"]
        await update.message.reply_text(
            f"✅ {c['name']} ({c['code']}, {c['country']})\n\n🗺 Куда летим? Введите город:"
        )
        return TRACK_TO_CITY

    context.user_data["from_candidates2"] = candidates
    lines = ["Найдено несколько вариантов, выберите номер:"]
    for i, c in enumerate(candidates, 1):
        lines.append(f"  {i}. {c['name']} ({c['code']}, {c['country']})")
    await update.message.reply_text("\n".join(lines))
    return TRACK_FROM_PICK2


async def track_from_pick2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    candidates = context.user_data.get("from_candidates2", [])
    try:
        idx = int(update.message.text.strip()) - 1
        c = candidates[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"Введите число от 1 до {len(candidates)}:")
        return TRACK_FROM_PICK2

    context.user_data["from_code2"] = c["code"]
    context.user_data["from_name2"] = c["name"]
    await update.message.reply_text(
        f"✅ {c['name']} ({c['code']})\n\n🗺 Куда летим? Введите город:"
    )
    return TRACK_TO_CITY


async def track_to_city(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.message.text.strip()
    candidates = await asyncio.to_thread(resolve_city, query)

    if not candidates:
        await update.message.reply_text(
            "❌ Город не найден. Попробуйте другое написание:"
        )
        return TRACK_TO_CITY

    if len(candidates) == 1:
        c = candidates[0]
        context.user_data["to_code"] = c["code"]
        context.user_data["to_name"] = c["name"]
        await update.message.reply_text(
            f"✅ {c['name']} ({c['code']}, {c['country']})\n\n"
            "➕ Второй город назначения? (или `-` чтобы пропустить):"
        )
        return TRACK_TO_CITY2

    context.user_data["to_candidates"] = candidates
    lines = ["Найдено несколько вариантов, выберите номер:"]
    for i, c in enumerate(candidates, 1):
        lines.append(f"  {i}. {c['name']} ({c['code']}, {c['country']})")
    await update.message.reply_text("\n".join(lines))
    return TRACK_TO_PICK


async def track_to_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    candidates = context.user_data.get("to_candidates", [])
    try:
        idx = int(update.message.text.strip()) - 1
        c = candidates[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"Введите число от 1 до {len(candidates)}:")
        return TRACK_TO_PICK

    context.user_data["to_code"] = c["code"]
    context.user_data["to_name"] = c["name"]
    await update.message.reply_text(
        f"✅ {c['name']} ({c['code']})\n\n"
        "➕ Второй город назначения? (или `-` чтобы пропустить):"
    )
    return TRACK_TO_CITY2


async def track_to_city2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    if text == "-":
        await update.message.reply_text("📅 Дата начала поиска (ДД.ММ.ГГГГ):")
        return TRACK_DATE_START

    candidates = await asyncio.to_thread(resolve_city, text)
    if not candidates:
        await update.message.reply_text(
            "❌ Город не найден. Попробуйте другое написание или `-` чтобы пропустить:"
        )
        return TRACK_TO_CITY2

    if len(candidates) == 1:
        c = candidates[0]
        context.user_data["to_code2"] = c["code"]
        context.user_data["to_name2"] = c["name"]
        await update.message.reply_text(
            f"✅ {c['name']} ({c['code']}, {c['country']})\n\n📅 Дата начала поиска (ДД.ММ.ГГГГ):"
        )
        return TRACK_DATE_START

    context.user_data["to_candidates2"] = candidates
    lines = ["Найдено несколько вариантов, выберите номер:"]
    for i, c in enumerate(candidates, 1):
        lines.append(f"  {i}. {c['name']} ({c['code']}, {c['country']})")
    await update.message.reply_text("\n".join(lines))
    return TRACK_TO_PICK2


async def track_to_pick2(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    candidates = context.user_data.get("to_candidates2", [])
    try:
        idx = int(update.message.text.strip()) - 1
        c = candidates[idx]
    except (ValueError, IndexError):
        await update.message.reply_text(f"Введите число от 1 до {len(candidates)}:")
        return TRACK_TO_PICK2

    context.user_data["to_code2"] = c["code"]
    context.user_data["to_name2"] = c["name"]
    await update.message.reply_text(
        f"✅ {c['name']} ({c['code']})\n\n📅 Дата начала поиска (ДД.ММ.ГГГГ):"
    )
    return TRACK_DATE_START


def _parse_user_date(text: str):
    """Parse date from user input. Supports ДД.ММ.ГГГГ and ГГГГ-ММ-ДД."""
    text = text.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


async def track_date_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    date_start = _parse_user_date(text)
    if date_start is None:
        await update.message.reply_text("❌ Неверный формат. Введите дату как ДД.ММ.ГГГГ:")
        return TRACK_DATE_START

    if date_start < datetime.now(MOSCOW_TZ).date():
        await update.message.reply_text("❌ Дата не может быть в прошлом. Введите снова:")
        return TRACK_DATE_START

    context.user_data["date_start"] = date_start.strftime("%Y-%m-%d")
    await update.message.reply_text("📅 Дата конца поиска (ДД.ММ.ГГГГ):")
    return TRACK_DATE_END


async def track_date_end(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    date_end = _parse_user_date(text)
    if date_end is None:
        await update.message.reply_text("❌ Неверный формат. Введите дату как ДД.ММ.ГГГГ:")
        return TRACK_DATE_END

    date_start = datetime.strptime(context.user_data["date_start"], "%Y-%m-%d").date()
    if date_end < date_start:
        await update.message.reply_text("❌ Дата конца раньше даты начала. Введите снова:")
        return TRACK_DATE_END

    context.user_data["date_end"] = date_end.strftime("%Y-%m-%d")
    await update.message.reply_text("💰 Максимальная цена (₽):")
    return TRACK_MAX_PRICE


async def track_max_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip().replace(" ", "")
    try:
        max_price = int(text)
        if max_price <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Введите положительное целое число:")
        return TRACK_MAX_PRICE

    context.user_data["max_price"] = max_price
    await update.message.reply_text("⏱ Максимальное время в пути (часы, например 15):")
    return TRACK_MAX_DURATION


async def track_max_duration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    text = update.message.text.strip()
    try:
        max_duration = float(text)
        if max_duration <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("❌ Введите положительное число часов:")
        return TRACK_MAX_DURATION

    d = context.user_data
    d["max_duration_hours"] = max_duration

    # Save watch
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    upsert_watch(
        user_id=user_id,
        chat_id=chat_id,
        from_code=d["from_code"],
        to_code=d["to_code"],
        from_name=d.get("from_name", ""),
        to_name=d.get("to_name", ""),
        from_code2=d.get("from_code2", ""),
        to_code2=d.get("to_code2", ""),
        from_name2=d.get("from_name2", ""),
        to_name2=d.get("to_name2", ""),
        date_start=d["date_start"],
        date_end=d["date_end"],
        max_price=d["max_price"],
        max_duration_hours=max_duration,
    )

    price_str = f"{d['max_price']:,}".replace(",", " ")
    ds = datetime.strptime(d["date_start"], "%Y-%m-%d").strftime("%d.%m.%Y")
    de = datetime.strptime(d["date_end"], "%Y-%m-%d").strftime("%d.%m.%Y")

    from_label = d["from_name"]
    if d.get("from_name2"):
        from_label += f" / {d['from_name2']}"
    to_label = d["to_name"]
    if d.get("to_name2"):
        to_label += f" / {d['to_name2']}"

    summary = (
        f"✅ *Мониторинг запущен!*\n\n"
        f"✈️ {from_label} → {to_label}\n"
        f"📅 {ds} — {de}\n"
        f"💰 до {price_str} ₽\n"
        f"⏱ до {max_duration} ч\n"
        f"🔄 пересадок: не более 1\n\n"
        f"Буду проверять каждые ~5 часов и присылать новые варианты.\n"
        f"Для остановки: /stop"
    )
    await update.message.reply_text(summary, parse_mode=ParseMode.MARKDOWN)
    return ConversationHandler.END


async def track_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    await update.message.reply_text("❌ Настройка мониторинга отменена.")
    context.user_data.clear()
    return ConversationHandler.END


async def _fallback_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Fallback: выход из диалога /track и запуск /now."""
    context.user_data.clear()
    await cmd_now(update, context)
    return ConversationHandler.END


async def _fallback_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Fallback: выход из диалога /track при любой другой команде."""
    context.user_data.clear()
    return ConversationHandler.END


# ── вспомогательные функции для multi-city watch ─────────────────────────────


def _watch_combinations(watch) -> list[tuple[str, str]]:
    """Все комбинации (origin, destination) из watch."""
    from_codes = [watch["from_code"]]
    if watch["from_code2"]:
        from_codes.append(watch["from_code2"])
    to_codes = [watch["to_code"]]
    if watch["to_code2"]:
        to_codes.append(watch["to_code2"])
    return [(o, d) for o in from_codes for d in to_codes]


def _watch_route_labels(watch) -> tuple[str, str]:
    """Возвращает (from_label, to_label) вида 'Барселона / Мадрид', 'Москва'."""
    from_parts = [watch["from_name"] or watch["from_code"]]
    if watch["from_code2"]:
        from_parts.append(watch["from_name2"] or watch["from_code2"])
    to_parts = [watch["to_name"] or watch["to_code"]]
    if watch["to_code2"]:
        to_parts.append(watch["to_name2"] or watch["to_code2"])
    return " / ".join(from_parts), " / ".join(to_parts)


def _watch_city_names(watch) -> dict:
    """Словарь {iata_code: city_name} для всех городов в watch."""
    names = {}
    if watch["from_name"]:
        names[watch["from_code"]] = watch["from_name"]
    if watch["from_code2"] and watch["from_name2"]:
        names[watch["from_code2"]] = watch["from_name2"]
    if watch["to_name"]:
        names[watch["to_code"]] = watch["to_name"]
    if watch["to_code2"] and watch["to_name2"]:
        names[watch["to_code2"]] = watch["to_name2"]
    return names


# ── /stop ────────────────────────────────────────────────────────────────────


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    if stop_watch(user_id):
        await update.message.reply_text("🛑 Мониторинг остановлен.")
    else:
        await update.message.reply_text("У вас нет активного мониторинга.")


# ── /now (моментальная проверка watch) ───────────────────────────────────────


async def cmd_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_id = update.effective_user.id
    watch = get_active_watch(user_id)
    if not watch:
        await update.message.reply_text("У вас нет активного мониторинга. Используйте /track")
        return

    await update.message.reply_text("🔍 Проверяю рейсы по вашему мониторингу…")

    combinations = _watch_combinations(watch)
    date_start = datetime.strptime(watch["date_start"], "%Y-%m-%d")
    date_end = datetime.strptime(watch["date_end"], "%Y-%m-%d")

    all_flights: list = []
    total_found = 0
    for origin, destination in combinations:
        logger.info(
            "/now: user_id=%s, %s→%s, %s..%s, price<=%s, dur<=%s",
            user_id, origin, destination,
            watch["date_start"], watch["date_end"],
            watch["max_price"], watch["max_duration_hours"],
        )
        try:
            flights = await asyncio.to_thread(
                get_cheap_flights,
                origin=origin,
                destination=destination,
                date_start=date_start,
                date_end=date_end,
                max_price=watch["max_price"],
                max_duration_hours=watch["max_duration_hours"],
                max_transfers=watch["max_transfers"],
            )
        except Exception as exc:
            logger.error("/now error (%s→%s): %s", origin, destination, exc, exc_info=True)
            await update.message.reply_text(f"❌ Ошибка при запросе {origin}→{destination}: {exc}")
            continue
        total_found += len(flights)
        all_flights.extend(flights)

    logger.info("/now: found %d flights total", total_found)

    if not all_flights:
        await update.message.reply_text("Подходящих рейсов не найдено.")
        update_last_checked(user_id)
        return

    new_flights = []
    for flight in all_flights:
        vk = make_variant_key(flight)
        if not is_variant_sent(user_id, vk):
            new_flights.append(flight)
            mark_variant_sent(user_id, vk)

    if new_flights:
        from_label, to_label = _watch_route_labels(watch)
        msg = format_monitor_notification(
            new_flights, from_label, to_label,
            city_names=_watch_city_names(watch),
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    else:
        await update.message.reply_text(
            f"Найдено {total_found} рейс(ов), но все уже были отправлены ранее."
        )

    update_last_checked(user_id)


# ── /start, /check (legacy) ─────────────────────────────────────────────────


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "👋 *Привет!*\n\n"
        "Я ищу дешёвые авиабилеты.\n\n"
        "Команды:\n"
        "• /track — настроить мониторинг рейсов\n"
        "• /now — моментальная проверка\n"
        "• /stop — остановить мониторинг\n"
        "• /check — разовая проверка Москва → Барселона/Мадрид"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def cmd_check(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text("🔍 Ищу рейсы, подождите…")
    message = await _build_legacy_message()
    await update.message.reply_text(message, parse_mode=ParseMode.MARKDOWN)


async def _build_legacy_message() -> str:
    """Legacy: сообщение по фиксированным маршрутам Москва → BCN/MAD."""
    lines = ["✈️ *Дешёвые рейсы из Москвы — ближайшие 7 дней*\n"]
    lines.append("Условия: ≤ 25 000 ₽ │ время в пути ≤ 15 ч │ один конец")

    for dest_code, dest_name in DESTINATIONS.items():
        lines.append(f"\n🏙 *Москва → {dest_name}*")
        flights = await asyncio.to_thread(
            get_cheap_flights, ORIGIN, dest_code, limit=5
        )
        if flights:
            for flight in flights:
                lines.append(format_flight_message(flight))
        else:
            lines.append("_Подходящих рейсов не найдено_")

    return "\n".join(lines)


# ── фоновый мониторинг ──────────────────────────────────────────────────────


async def monitor_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic job: check due watches, send new variants."""
    due_watches = get_due_watches(MONITOR_DELAY_HOURS)
    if not due_watches:
        return

    logger.info("Мониторинг: %d watch(es) к проверке", len(due_watches))

    for watch in due_watches:
        user_id = watch["user_id"]
        chat_id = watch["chat_id"]
        today = datetime.now(MOSCOW_TZ).date()

        # Auto-expire
        date_end = datetime.strptime(watch["date_end"], "%Y-%m-%d").date()
        if today > date_end:
            expire_watch(user_id)
            logger.info("Watch user_id=%s expired (date_end=%s)", user_id, watch["date_end"])
            continue

        date_start = datetime.strptime(watch["date_start"], "%Y-%m-%d")
        date_end_dt = datetime.strptime(watch["date_end"], "%Y-%m-%d")
        combinations = _watch_combinations(watch)

        all_flights: list = []
        had_error = False
        for origin, destination in combinations:
            try:
                flights = await asyncio.to_thread(
                    get_cheap_flights,
                    origin=origin,
                    destination=destination,
                    date_start=date_start,
                    date_end=date_end_dt,
                    max_price=watch["max_price"],
                    max_duration_hours=watch["max_duration_hours"],
                    max_transfers=watch["max_transfers"],
                )
                all_flights.extend(flights)
            except Exception as exc:
                logger.error("Ошибка при проверке watch user_id=%s (%s→%s): %s", user_id, origin, destination, exc)
                had_error = True

        if had_error and not all_flights:
            update_last_checked(user_id)
            continue

        # Filter out already-sent variants
        new_flights = []
        for flight in all_flights:
            vk = make_variant_key(flight)
            if not is_variant_sent(user_id, vk):
                new_flights.append(flight)
                mark_variant_sent(user_id, vk)

        if new_flights:
            from_label, to_label = _watch_route_labels(watch)
            msg = format_monitor_notification(
                new_flights, from_label, to_label,
                city_names=_watch_city_names(watch),
            )
            try:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=msg,
                    parse_mode=ParseMode.MARKDOWN,
                    disable_web_page_preview=True,
                )
                logger.info(
                    "Отправлено %d новых вариантов user_id=%s", len(new_flights), user_id
                )
            except Exception as exc:
                logger.error("Ошибка отправки user_id=%s: %s", user_id, exc)

        update_last_checked(user_id)


# ── точка входа ──────────────────────────────────────────────────────────────


def main() -> None:
    init_db()

    app = Application.builder().token(TELEGRAM_TOKEN).build()

    # /track conversation
    track_conv = ConversationHandler(
        entry_points=[CommandHandler("track", cmd_track)],
        states={
            TRACK_FROM_CITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_from_city)],
            TRACK_FROM_PICK: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_from_pick)],
            TRACK_FROM_CITY2: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_from_city2)],
            TRACK_FROM_PICK2: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_from_pick2)],
            TRACK_TO_CITY: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_to_city)],
            TRACK_TO_PICK: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_to_pick)],
            TRACK_TO_CITY2: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_to_city2)],
            TRACK_TO_PICK2: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_to_pick2)],
            TRACK_DATE_START: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_date_start)],
            TRACK_DATE_END: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_date_end)],
            TRACK_MAX_PRICE: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_max_price)],
            TRACK_MAX_DURATION: [MessageHandler(filters.TEXT & ~filters.COMMAND, track_max_duration)],
        },
        fallbacks=[
            CommandHandler("stop", track_cancel),
            CommandHandler("now", _fallback_now),
            CommandHandler("start", _fallback_cmd),
            CommandHandler("check", _fallback_cmd),
        ],
    )

    app.add_handler(track_conv)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("check", cmd_check))
    app.add_handler(CommandHandler("now", cmd_now))
    app.add_handler(CommandHandler("stop", cmd_stop))

    # Monitoring job — every 30 minutes
    app.job_queue.run_repeating(
        monitor_job,
        interval=MONITOR_INTERVAL_SECONDS,
        first=60,  # первый запуск через 1 минуту после старта
        name="monitor_flights",
    )

    logger.info("Бот запущен. Мониторинг каждые %d мин.", MONITOR_INTERVAL_SECONDS // 60)
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
