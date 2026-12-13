#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-shot Yandex Maps booking check for GitHub Actions.

Secrets are read only from environment variables provided by GitHub Actions.
No local browser profile, personal cookies, VPN, proxy, CAPTCHA bypass, or booking action.
"""
import html
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import requests
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "known_slots.json"

DEFAULT_BOOKING_URL = (
    "https://yandex.ru/maps/org/iskusstvo_krasoty/180306223028/"
    "?booking%5Bpage%5D=schedule"
    "&booking%5Bpermalink%5D=180306223028"
    "&booking%5BresourceId%5D=3870345"
    "&booking%5BserviceIds%5D=23225854"
    "&booking%5Bsource%5D=place_view_booking_button"
    "&ll=37.540793%2C55.928975&z=13"
)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
BOOKING_URL = os.getenv("YANDEX_BOOKING_URL", DEFAULT_BOOKING_URL).strip() or DEFAULT_BOOKING_URL
WEEKDAY_START = os.getenv("WEEKDAY_START_TIME", "18:30").strip()
try:
    MIN_HOUR, MIN_MINUTE = (int(x) for x in WEEKDAY_START.split(":"))
except Exception:
    MIN_HOUR, MIN_MINUTE = 18, 30

def load_state():
    if not STATE_FILE.exists():
        return {"notified": [], "last_hourly_report_utc": None}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("notified", [])
            data.setdefault("last_hourly_report_utc", None)
            return data
    except Exception as exc:
        print(f"⚠️ Не удалось прочитать историю: {exc}")
    return {"notified": [], "last_hourly_report_utc": None}

def save_state(state):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)

def suitable(iso_value):
    dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
    # API timestamps carry Moscow offset; weekday/hour are evaluated in that offset.
    if dt.weekday() >= 5:
        return True
    return (dt.hour, dt.minute) >= (MIN_HOUR, MIN_MINUTE)

def pretty(iso_value):
    dt = datetime.fromisoformat(iso_value.replace("Z", "+00:00"))
    weekdays = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
    return dt.strftime(f"%d.%m.%Y ({weekdays[dt.weekday()]}) %H:%M")

def send_telegram(message, silent=False):
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("В GitHub Secrets отсутствует TELEGRAM_BOT_TOKEN или TELEGRAM_CHAT_ID.")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_notification": silent,
        },
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError("Telegram вернул ошибку отправки.")
    return True

def replace_query_value(url, key, value):
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    updated = []
    replaced = False
    for k, v in pairs:
        if k == key:
            updated.append((k, value))
            replaced = True
        else:
            updated.append((k, v))
    if not replaced:
        updated.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(updated), parts.fragment))


def collect_slots():
    captured_dates = []
    timeslots_template = None
    dates_template = None
    dates_response_seen = False
    observed_slots = set()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                locale="ru-RU",
                timezone_id="Europe/Moscow"
            )
            page = context.new_page()

            def on_failed(request):
                if "yandex" in request.url:
                    print(
                        "❌ Не удалось загрузить запрос:",
                        urlsplit(request.url).path,
                        request.failure
                    )

            def on_response(response):
                nonlocal timeslots_template, dates_template, dates_response_seen

                path = urlsplit(response.url).path
                if "/maps/api/slow/booking/" not in path:
                    return

                print(f"📡 Яндекс API: HTTP {response.status} — {path}")

                try:
                    if response.status != 200:
                        return

                    payload = response.json()
                    print(
                        "📋 Формат ответа:",
                        list(payload.keys()) if isinstance(payload, dict)
                        else type(payload).__name__
                    )

                    if "/getDates" in path:
                        dates_template = response.url
                        dates_response_seen = True
                        data = payload.get("data", [])
                        print("📅 Элементов календаря:", len(data or []))

                        for item in data or []:
                            day = item.get("date")
                            if day:
                                captured_dates.append(day)

                    elif "/getTimeslots" in path:
                        timeslots_template = timeslots_template or response.url
                        data = payload.get("data", [])
                        print("🕒 Элементов расписания:", len(data or []))

                        for item in data or []:
                            value = item.get("datetime")
                            if value:
                                observed_slots.add(value)

                except Exception as exc:
                    print("⚠️ Ошибка разбора ответа:", repr(exc))

            page.on("requestfailed", on_failed)
            page.on("response", on_response)

            print("🌐 Открываю расписание Яндекса…")
            try:
                page.goto(
                    BOOKING_URL,
                    wait_until="commit",
                    timeout=35000
                )
            except Exception as exc:
                print("⚠️ Ошибка навигации:", repr(exc))

            page.wait_for_timeout(20000)

            print("🌐 Итоговый адрес:", urlsplit(page.url).path)
            try:
                print("📄 Заголовок страницы:", page.title())
            except Exception:
                pass

            print("📅 Ответ getDates получен:", dates_response_seen)
            print("📅 Дат найдено:", len(captured_dates))
            print("🕒 Ответ getTimeslots получен:", bool(timeslots_template))

            if dates_response_seen and not captured_dates:
                print("ℹ️ Яндекс вернул пустой календарь.")
                return []

            if not (dates_template and timeslots_template and captured_dates):
                raise RuntimeError(
                    "Диагностика: Яндекс не передал все необходимые ответы. "
                    "Смотри строки 📡, ❌ и 📅 выше."
                )

            request_context = context.request
            headers = {
                "Referer": BOOKING_URL,
                "Accept": "application/json, text/plain, */*"
            }

            for day in sorted(set(captured_dates)):
                target_url = replace_query_value(
                    timeslots_template, "date", day
                )
                api_response = request_context.get(
                    target_url,
                    headers=headers,
                    timeout=20000
                )

                print(
                    f"📡 Расписание {day}: HTTP {api_response.status}"
                )

                if api_response.status != 200:
                    raise RuntimeError(
                        f"Яндекс вернул HTTP {api_response.status} для даты {day}."
                    )

                payload = api_response.json()
                if not isinstance(payload, dict) or not isinstance(
                    payload.get("data"), list
                ):
                    raise RuntimeError(
                        f"Неожиданный формат расписания для даты {day}."
                    )

                for item in payload["data"]:
                    value = item.get("datetime")
                    if value:
                        observed_slots.add(value)

        finally:
            browser.close()

    return sorted(observed_slots)


def main():
    if not BOT_TOKEN or not CHAT_ID:
        raise RuntimeError("Добавь TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в GitHub → Settings → Secrets and variables → Actions.")

    print("Монитор записи — «Искусство красоты», мастер Александра")
    print(f"Будни: с {WEEKDAY_START}; выходные: любое время.")
    print("Один запуск = одна проверка; следующий запуск планирует GitHub Actions.")

    state = load_state()
    notified = set(str(x) for x in state.get("notified", []))

    all_slots = collect_slots()
    valid = sorted({slot for slot in all_slots if suitable(slot)})
    new_slots = [slot for slot in valid if slot not in notified]
    print(f"Свободных начал: {len(all_slots)}; подходящих: {len(valid)}; новых: {len(new_slots)}")

    if new_slots:
        lines = ["🆕 <b>Новые свободные окна у Александры:</b>", ""]
        lines.extend(f"• {html.escape(pretty(slot))}" for slot in new_slots)
        lines.extend(["", "Запись: " + BOOKING_URL])
        send_telegram("\n".join(lines))
        notified.update(new_slots)
        state["notified"] = sorted(notified)
        save_state(state)
        print("✅ Уведомление о новых окнах отправлено.")

    now = datetime.now(timezone.utc)
    last_value = state.get("last_hourly_report_utc")
    if last_value:
        last_report = datetime.fromisoformat(last_value.replace("Z", "+00:00"))
    else:
        # Первый часовой отчёт — не раньше чем через час после первой успешной проверки.
        last_report = now

    if not valid and (now - last_report).total_seconds() >= 3600:
        send_telegram(
            "Проверил для тебя записи. Подходящих не найдено",
            silent=True,
        )
        state["last_hourly_report_utc"] = now.isoformat()
        state["notified"] = sorted(notified)
        save_state(state)
        print("📩 Отправлен бесшумный часовой отчёт.")
    else:
        state["notified"] = sorted(notified)
        if not state.get("last_hourly_report_utc"):
            state["last_hourly_report_utc"] = now.isoformat()
        save_state(state)
        print("Часовой отчёт пока не требуется.")

if __name__ == "__main__":
    main()
