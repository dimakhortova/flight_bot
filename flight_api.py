from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from typing import Optional

import requests

logger = logging.getLogger(__name__)

TRAVELPAYOUTS_TOKEN = os.getenv("TRAVELPAYOUTS_TOKEN")

MAX_PRICE_RUB = 30_000
MAX_DURATION_MINUTES = 15 * 60  # 15 часов

AIRLINE_NAMES = {
    "SU": "Аэрофлот",
    "S7": "S7 Airlines",
    "U6": "Уральские авиалинии",
    "DP": "Победа",
    "FV": "Россия",
    "5N": "Smartavia",
    "IB": "Iberia",
    "VY": "Vueling",
    "FR": "Ryanair",
    "LH": "Lufthansa",
    "TK": "Turkish Airlines",
    "PC": "Pegasus",
    "W4": "Wizz Air",
    "W6": "Wizz Air",
    "VF": "iFly",
    "UX": "Air Europa",
    "QR": "Qatar Airways",
    "EK": "Emirates",
    "EY": "Etihad",
    "AF": "Air France",
    "KL": "KLM",
    "BA": "British Airways",
    "AZ": "ITA Airways",
    "OS": "Austrian",
    "LO": "LOT",
    "BT": "airBaltic",
    "A3": "Aegean",
    "HY": "Uzbekistan Airways",
    "KC": "Air Astana",
    "B2": "Белавиа",
    "N4": "Северный ветер",
    "UT": "UTair",
}


def resolve_city(query: str, locale: str = "ru") -> list[dict]:
    """Resolve a free-form city name to Travelpayouts location candidates.

    Returns a list of dicts: [{"code": "MOW", "name": "Москва", "country": "RU"}, ...]
    Filters to cities only (not individual airports).
    """
    url = "https://autocomplete.travelpayouts.com/places2"
    params = {
        "term": query,
        "locale": locale,
        "types[]": "city",
    }
    try:
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.error("Ошибка резолва города '%s': %s", query, exc)
        return []

    candidates = []
    for item in data:
        code = item.get("code", "")
        name = item.get("name", "")
        country = item.get("country_name", "") or item.get("country_code", "")
        if code and name:
            candidates.append({"code": code, "name": name, "country": country})

    return candidates[:5]


def get_cheap_flights(
    origin: str,
    destination: str,
    date_start: Optional[datetime] = None,
    date_end: Optional[datetime] = None,
    max_price: int = MAX_PRICE_RUB,
    max_duration_hours: float = 15.0,
    max_transfers: int = 1,
    limit: int = 0,
) -> list[dict]:
    """Возвращает список дешёвых рейсов, отсортированных по цене.

    Если date_start/date_end не заданы — ищет на ближайшие 7 дней (legacy).
    limit=0 означает без ограничения количества (для мониторинга).
    """
    today = datetime.now()
    if date_start is None:
        date_start = today
    if date_end is None:
        date_end = today + timedelta(days=7)

    # Только будущие вылеты
    effective_start = max(date_start.date() if hasattr(date_start, 'date') else date_start,
                         today.date())
    effective_end = date_end.date() if hasattr(date_end, 'date') else date_end

    months_to_check = _get_months_range_for_dates(effective_start, effective_end)
    max_duration_minutes = int(max_duration_hours * 60)

    all_tickets: list[dict] = []
    for month in months_to_check:
        tickets = _fetch_month(origin, destination, month)
        all_tickets.extend(tickets)

    filtered = []
    for ticket in all_tickets:
        dep_date = _parse_date(ticket.get("departure_at", ""))
        if dep_date is None:
            continue
        if not (effective_start <= dep_date <= effective_end):
            continue
        if ticket["price"] > max_price:
            continue
        transfers = ticket.get("transfers", 0) or 0
        if transfers > max_transfers:
            continue
        duration = ticket.get("duration", 0) or 0
        if duration > 0 and duration > max_duration_minutes:
            continue
        filtered.append(ticket)

    filtered.sort(key=lambda t: t["price"])
    if limit > 0:
        return filtered[:limit]
    return filtered


def _get_months_range_for_dates(start, end) -> list[str]:
    """Возвращает список месяцев YYYY-MM, покрывающих диапазон дат."""
    months = []
    current = start.replace(day=1)
    end_month = end.replace(day=1)
    while current <= end_month:
        months.append(current.strftime("%Y-%m"))
        if current.month == 12:
            current = current.replace(year=current.year + 1, month=1)
        else:
            current = current.replace(month=current.month + 1)
    return months


def _fetch_airline_calendar(origin: str, destination: str, month: str) -> dict:
    """Fetch airline info per date from /v1/prices/calendar. Returns {date_str: {airline, flight_number}}."""
    url = "https://api.travelpayouts.com/v1/prices/calendar"
    params = {
        "origin": origin,
        "destination": destination,
        "depart_date": month,
        "currency": "rub",
        "token": TRAVELPAYOUTS_TOKEN,
    }
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Calendar API error (%s→%s): %s", origin, destination, exc)
        return {}

    if not data.get("success"):
        return {}

    result = {}
    for _date_key, ticket in data.get("data", {}).items():
        dep = ticket.get("departure_at", "")
        date_part = dep[:10] if dep else ""
        if date_part:
            result[date_part] = {
                "airline": ticket.get("airline", ""),
                "flight_number": str(ticket.get("flight_number") or ""),
                "departure_at": dep,
            }
    return result


def _fetch_month(origin: str, destination: str, month: str) -> list[dict]:
    """Запрашивает билеты на месяц: v2 для цен (one-way), v1/calendar для авиакомпаний."""
    # 1. Prices from v2 (one-way)
    url = "https://api.travelpayouts.com/v2/prices/latest"
    params = {
        "origin": origin,
        "destination": destination,
        "beginning_of_period": f"{month}-01",
        "period_type": "month",
        "currency": "rub",
        "limit": 30,
        "sorting": "price",
        "one_way": "true",
        "token": TRAVELPAYOUTS_TOKEN,
    }
    try:
        resp = requests.get(url, params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        logger.error("Ошибка запроса к Travelpayouts (%s → %s, %s): %s", origin, destination, month, exc)
        return []
    except ValueError as exc:
        logger.error("Некорректный JSON от Travelpayouts: %s", exc)
        return []

    if not data.get("success"):
        logger.warning("Travelpayouts вернул success=false: %s", data)
        return []

    # 2. Airline info from v1/calendar (best-effort)
    airline_cal = _fetch_airline_calendar(origin, destination, month)

    tickets = []
    for ticket in data.get("data", []):
        depart_date = ticket.get("depart_date", "")
        # Try to get airline info for this date from calendar
        cal_info = airline_cal.get(depart_date, {})
        airline = cal_info.get("airline", "")
        flight_number = cal_info.get("flight_number", "")
        # Use departure_at from calendar if available (has real time)
        dep_at = cal_info.get("departure_at", "")
        if not dep_at and depart_date:
            dep_at = f"{depart_date}T00:00:00"

        tickets.append(
            {
                "price": ticket.get("value", 0),
                "airline": airline,
                "flight_number": flight_number,
                "departure_at": dep_at,
                "transfers": ticket.get("number_of_changes", 0),
                "duration": ticket.get("duration", 0),
                "origin": origin,
                "destination": destination,
            }
        )
    return tickets


def _build_aviasales_link(flight: dict) -> str:
    """Build an Aviasales search link for a flight."""
    origin = flight.get("origin", "")
    destination = flight.get("destination", "")
    dep_dt = _parse_datetime(flight.get("departure_at", ""))
    if not dep_dt or not origin or not destination:
        return ""
    date_str = dep_dt.strftime("%d%m")
    return f"https://www.aviasales.ru/search/{origin}{date_str}{destination}1"


def format_flight_message(flight: dict) -> str:
    """Форматирует один рейс в строку для Telegram-сообщения."""
    dep_dt = _parse_datetime(flight.get("departure_at", ""))
    if dep_dt:
        # Показываем время, только если оно не 00:00 (т.е. реальное)
        if dep_dt.hour == 0 and dep_dt.minute == 0:
            dep_str = dep_dt.strftime("%d.%m")
        else:
            dep_str = dep_dt.strftime("%d.%m %H:%M")
    else:
        dep_str = "—"

    price_str = f"{flight['price']:,}".replace(",", " ")

    transfers = flight.get("transfers", 0)
    transfers_str = "прямой" if transfers == 0 else f"{transfers} пересадка"

    duration = flight.get("duration", 0) or 0
    duration_str = ""
    if duration > 0:
        h, m = divmod(duration, 60)
        duration_str = f" │ ⏱ {h}ч {m:02d}м"

    airline_code = flight.get("airline", "")
    airline_name = AIRLINE_NAMES.get(airline_code, airline_code)
    flight_num = flight.get("flight_number", "")
    flight_label = f"{airline_name} {flight_num}".strip() if airline_name else ""

    link = _build_aviasales_link(flight)

    line = f"🗓 {dep_str} │ 💰 {price_str} ₽ │ {transfers_str}{duration_str}"
    if flight_label:
        line += f" │ ✈️ {flight_label}"
    if link:
        line += f"\n🔗 [Посмотреть на Aviasales]({link})"
    return line


# ── variant key (dedup) ──────────────────────────────────────────────────────


def make_variant_key(flight: dict) -> str:
    """Build a stable dedup key for a flight variant.

    Key: origin|destination|dep_date|price|airline|flight_number
    If airline or flight_number is missing, transfers and duration are added
    as fallback to distinguish otherwise identical keys.
    """
    dep_date = ""
    dep_dt = _parse_datetime(flight.get("departure_at", ""))
    if dep_dt:
        dep_date = dep_dt.strftime("%Y-%m-%d")

    airline = (flight.get("airline") or "").strip().upper()
    flight_number = str(flight.get("flight_number") or "").strip()

    parts = [
        flight.get("origin", ""),
        flight.get("destination", ""),
        dep_date,
        str(flight.get("price", 0)),
        airline,
        flight_number,
    ]

    if not airline or not flight_number:
        parts.append(str(flight.get("transfers", 0)))
        parts.append(str(flight.get("duration", 0)))

    return "|".join(parts)


def format_monitor_notification(
    flights: list[dict],
    from_label: str,
    to_label: str,
    city_names: dict | None = None,
) -> str:
    """Format a notification message about newly found flight variants.

    from_label / to_label — отображаемые названия, например 'Барселона / Мадрид'.
    city_names — опциональный словарь {iata_code: city_name} для группировки по маршруту.
    """
    routes = {(f.get("origin", ""), f.get("destination", "")) for f in flights}
    multi_route = len(routes) > 1

    lines = [f"🔔 *Новые рейсы {from_label} → {to_label}*\n"]

    if multi_route:
        from collections import defaultdict
        by_route: dict = defaultdict(list)
        for f in flights:
            by_route[(f.get("origin", ""), f.get("destination", ""))].append(f)

        for (orig, dest), route_flights in sorted(by_route.items()):
            orig_name = (city_names or {}).get(orig, orig)
            dest_name = (city_names or {}).get(dest, dest)
            lines.append(f"*{orig_name} → {dest_name}*")
            for f in route_flights:
                lines.append(format_flight_message(f))
            lines.append("")
    else:
        for f in flights:
            lines.append(format_flight_message(f))

    return "\n".join(lines)


# ── вспомогательные функции ───────────────────────────────────────────────────

def _parse_date(value: str):
    dt = _parse_datetime(value)
    return dt.date() if dt else None


def _parse_datetime(value: str) -> Optional[datetime]:
    if not value:
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(value[:19], fmt[:len(fmt.replace("%z", ""))])
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None
