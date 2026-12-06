#!/usr/bin/env python3
"""Следит за графиками отключений ДТЭК (dtek-oem.com.ua) и шлёт изменения в Telegram.

Запускается по расписанию (cron на сервере, см. run.sh). Состояние хранится в STATE_FILE.

Переменные окружения:
  TELEGRAM_TOKEN  токен бота от @BotFather
  CHAT_ID         ваш chat_id (узнать: python3 monitor.py --chat-id)
  ADDRESS_CITY    адрес, как на сайте: населённый пункт ("м. Одеса"),
  ADDRESS_STREET  улица ("просп. Князя Володимира Великого"),
  ADDRESS_HOUSE   номер дома ("148"). С адресом бот сам узнаёт очередь
                  и следит за статусом отключения по дому.
  QUEUES          очереди через запятую, например "3.2,4.1", если адрес не задан; пусто = все 12
                  (старое имя GROUPS тоже работает, но в bash оно зарезервировано)
  REMIND_BEFORE   за сколько минут до отключения/включения по графику напоминать (по умолчанию 30, 0 = выкл.)
  DRY_RUN=1       печатать сообщения в консоль вместо отправки
"""
import difflib
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

URL = "https://www.dtek-oem.com.ua/ua/shutdowns"
MIRROR_URL = "https://raw.githubusercontent.com/mrkaktuz/outages-data/data/dtek-oem.json"
STATE_FILE = os.environ.get("STATE_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"))
TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("CHAT_ID", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
FAIL_ALERT_AFTER = 3  # сколько неудачных проверок подряд до сообщения об ошибке
ADDR_FAIL_ALERT_AFTER = 6  # то же для проверки адреса (~30 минут)
AJAX_URL = "https://www.dtek-oem.com.ua/ua/ajax"
ADDRESS = tuple(os.environ.get(k, "").strip() for k in ("ADDRESS_CITY", "ADDRESS_STREET", "ADDRESS_HOUSE"))
HAS_ADDRESS = bool(ADDRESS[0] and ADDRESS[2])
EMERGENCY = "Екстренні відключення"
# За сколько минут до отключения/включения по графику присылать напоминание (0 = не присылать).
REMIND_BEFORE = int(os.environ.get("REMIND_BEFORE") or 30)
REMIND_MAX_QUEUES = 3  # напоминания только если отслеживается немного очередей, а не все 12


def _kyiv_tz():
    """Киевское время. zoneinfo есть только в Python 3.9+; на старых системах
    берём часовой пояс системы через TZ (в старых tzdata он называется Europe/Kiev)."""
    try:
        from zoneinfo import ZoneInfo
        for name in ("Europe/Kyiv", "Europe/Kiev"):
            try:
                return ZoneInfo(name)
            except Exception:  # noqa: BLE001
                pass
    except ImportError:
        pass
    name = "Europe/Kyiv" if os.path.exists("/usr/share/zoneinfo/Europe/Kyiv") else "Europe/Kiev"
    os.environ["TZ"] = name
    time.tzset()
    return None  # None = локальное время процесса, то есть теперь киевское


KYIV = _kyiv_tz()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WEEKDAYS_FULL = {"1": "понедельник", "2": "вторник", "3": "среда", "4": "четверг",
                 "5": "пятница", "6": "суббота", "7": "воскресенье"}

# Как каждое значение часового слота раскладывается на две получасовки:
# "off" значит света точно нет, "maybe" значит возможно отключение.
HALVES = {
    "yes": (None, None),
    "no": ("off", "off"),
    "first": ("off", None),
    "second": (None, "off"),
    "maybe": ("maybe", "maybe"),
    "mfirst": ("maybe", None),
    "msecond": (None, "maybe"),
}


# ---------- загрузка и разбор страницы ----------

class AddressError(Exception):
    """Адрес из настроек не найден на сайте: ошибка в .env, а не сбой сети."""


def open_site():
    """Сайт ДТЭК напрямую. С серверов GitHub обычно отвечает 403 (защита Imperva)."""
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    headers = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml",
               "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8"}
    req = urllib.request.Request(URL, headers=headers)
    with opener.open(req, timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
    if "DisconSchedule.fact" not in html:
        raise RuntimeError("на странице нет данных графика (сработала защита сайта)")
    return opener, html


def suggest(value, options):
    close = difflib.get_close_matches(value, options, n=5, cutoff=0.5)
    return f" Похожие варианты: {', '.join(close)}." if close else ""


def lookup_address(opener, html):
    """Тот же запрос, что делает страница при вводе адреса (жёлтый блок «За вашою адресою…»)."""
    city, street, house = ADDRESS
    streets = extract(html, "streets")
    if city not in streets:
        raise AddressError(f"населённый пункт «{city}» не найден.{suggest(city, list(streets))}")
    city_streets = streets[city]
    if city_streets != [""] and street not in city_streets:
        raise AddressError(f"улица «{street}» в «{city}» не найдена.{suggest(street, city_streets)}")
    m = re.search(r'name="csrf-token" content="([^"]+)"', html)
    if not m:
        raise RuntimeError("на странице нет CSRF-токена")
    form = {"method": "getHomeNum",
            "data[0][name]": "city", "data[0][value]": city,
            "data[1][name]": "street", "data[1][value]": street,
            "data[2][name]": "updateFact", "data[2][value]": extract(html, "fact").get("update", "")}
    req = urllib.request.Request(AJAX_URL, data=urllib.parse.urlencode(form).encode(), headers={
        "User-Agent": UA, "X-CSRF-Token": m.group(1), "X-Requested-With": "XMLHttpRequest",
        "Referer": URL, "Accept": "application/json, text/javascript, */*; q=0.01"})
    with opener.open(req, timeout=20) as r:
        answer = json.load(r)
    if not answer.get("result"):
        raise RuntimeError(f"сайт не вернул данные по адресу: {str(answer)[:200]}")
    houses = answer.get("data") or {}
    if house not in houses:
        raise AddressError(f"дом «{house}» на «{street}» не найден.{suggest(house, list(houses))}")
    h = houses[house]
    return {
        "queues": sorted(h.get("sub_type_reason") or []),
        "sub_type": h.get("sub_type") or "",
        "start": h.get("start_date") or "",
        "end": h.get("end_date") or "",
        "type": str(h.get("type") or ""),
        "updated": answer.get("updateTimestamp") or "",
    }


def fetch_mirror():
    """Зеркало github.com/mrkaktuz/outages-data: открывает сайт браузером каждые ~5 мин
    и публикует исходные fact/preset без изменений."""
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(MIRROR_URL, headers={"User-Agent": "dtek-monitor"})
            with urllib.request.urlopen(req, timeout=30) as r:
                doc = json.load(r)
            status = doc.get("status", {})
            if not status.get("ok"):
                raise RuntimeError(f"зеркало не смогло получить данные с сайта ({status.get('code')})")
            return doc["raw"]["fact"], doc["raw"]["preset"]
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(5 * (attempt + 1))
    raise last


def fetch():
    """Возвращает (fact, preset, address). address: None, если адрес не задан;
    {"ok": данные}, {"config_error": текст} или {"error": текст}."""
    try:
        opener, html = open_site()
        fact, preset = extract(html, "fact"), extract(html, "preset")
    except Exception as e:  # noqa: BLE001
        print(f"Сайт напрямую недоступен ({e}), беру данные из зеркала", file=sys.stderr)
        fact, preset = fetch_mirror()
        address = {"error": f"сайт недоступен напрямую ({e})"} if HAS_ADDRESS else None
        return fact, preset, address
    if not HAS_ADDRESS:
        return fact, preset, None
    try:
        return fact, preset, {"ok": lookup_address(opener, html)}
    except AddressError as e:
        return fact, preset, {"config_error": str(e)}
    except Exception as e:  # noqa: BLE001
        print(f"Не удалось проверить адрес: {e}", file=sys.stderr)
        return fact, preset, {"error": str(e)}


def extract(html, name):
    marker = f"DisconSchedule.{name}"
    i = html.find(marker)
    if i < 0:
        raise RuntimeError(f"не найден {marker}")
    i = html.index("=", i) + 1
    obj, _ = json.JSONDecoder().raw_decode(html[i:].lstrip())
    return obj


def parse(fact, preset):
    hours = [str(h) for h in range(1, 25)]
    days = {ts: {g: [slots.get(h, "yes") for h in hours] for g, slots in groups.items()}
            for ts, groups in fact.get("data", {}).items()}
    plan = {g: {d: [slots.get(h, "yes") for h in hours] for d, slots in week.items()}
            for g, week in preset.get("data", {}).items()}
    return {
        "update": fact.get("update", ""),
        "today": str(fact.get("today", "")),
        "days": days,
        "plan": plan,
        "names": preset.get("sch_names", {}),
    }


# ---------- форматирование ----------

def ranges(cells, kind):
    halves = []
    for v in cells:
        halves.extend(HALVES.get(v, (None, None)))
    out, start = [], None
    for i, h in enumerate(halves + [None]):
        if h == kind and start is None:
            start = i
        elif h != kind and start is not None:
            out.append(f"{start // 2:02d}:{30 * (start % 2):02d}–{i // 2:02d}:{30 * (i % 2):02d}")
            start = None
    return out


def describe(cells):
    off, maybe = ranges(cells, "off"), ranges(cells, "maybe")
    parts = []
    if off:
        parts.append("нет света " + ", ".join(off))
    if maybe:
        parts.append("возможно " + ", ".join(maybe))
    return "; ".join(parts) if parts else "без отключений"


def day_title(ts):
    d = datetime.fromtimestamp(int(ts), KYIV)
    return f"{d:%d.%m} ({WEEKDAYS[d.weekday()]})"


def group_name(snap, g):
    return snap["names"].get(g, g).replace("Черга", "Очередь")


def selected_groups(snap):
    all_groups = sorted({g for day in snap["days"].values() for g in day} | set(snap["plan"]))
    addr = snap.get("address")
    if addr and addr.get("queues"):
        return [g for g in all_groups if g in addr["queues"]]
    raw = (os.environ.get("QUEUES") or os.environ.get("GROUPS") or "").strip()
    if not raw:
        return all_groups
    wanted = {"GPV" + x.strip().upper().replace("GPV", "") for x in raw.split(",") if x.strip()}
    return [g for g in all_groups if g in wanted]


def full_day(snap, ts, groups):
    lines = [f"📅 {day_title(ts)}"]
    for g in groups:
        cells = snap["days"][ts].get(g)
        if cells:
            icon = "🟢" if describe(cells) == "без отключений" else "🔴"
            lines.append(f"{icon} {group_name(snap, g)}: {describe(cells)}")
    return "\n".join(lines)


def diff(old, new):
    groups = selected_groups(new)
    blocks = []
    for ts in sorted(new["days"], key=int):
        if int(ts) < int(new["today"] or 0):
            continue
        if ts not in old.get("days", {}):
            blocks.append("🆕 Опубликован график\n" + full_day(new, ts, groups))
            continue
        lines = []
        for g in groups:
            a, b = old["days"][ts].get(g), new["days"][ts].get(g)
            if a != b and b is not None:
                was = describe(a) if a else "нет данных"
                lines.append(f"✏️ {group_name(new, g)}\n   было: {was}\n   стало: {describe(b)}")
        if lines:
            blocks.append(f"⚠️ Изменился график на {day_title(ts)}\n" + "\n".join(lines))

    plan_lines = []
    for g in groups:
        a_week, b_week = old.get("plan", {}).get(g, {}), new["plan"].get(g, {})
        for d in sorted(b_week, key=int):
            if a_week.get(d) != b_week[d]:
                plan_lines.append(f"• {group_name(new, g)}, {WEEKDAYS_FULL.get(d, d)}: {describe(b_week[d])}")
    if plan_lines and old.get("plan"):
        blocks.append("🗓 Изменился недельный прогноз\n" + "\n".join(plan_lines))
    return blocks


# ---------- статус по адресу ----------

OUTAGE_KEYS = ("sub_type", "start", "end", "type")


def short_time(s):
    return re.sub(r"(\d{2}\.\d{2})\.\d{4}", r"\1", s)  # "15:30 06.12.2026" -> "15:30 06.12"


def queue_names(addr):
    return ", ".join(q.replace("GPV", "") for q in addr.get("queues") or []) or "не определена"


def address_label():
    city, street, house = ADDRESS
    return f"📍 {street or city}, {house}"


def has_outage(a):
    return bool(a.get("sub_type") or a.get("start") or a.get("end"))


def address_status(a):
    if not has_outage(a):
        return "🟢 Сейчас отключений по адресу нет"
    reason = "планові ремонтні роботи" if a["type"] == "1" else (a["sub_type"] or "не указана")
    lines = ["🔴 Сейчас по адресу нет света", f"Причина: {reason}"]
    if a["start"]:
        lines.append(f"Начало: {short_time(a['start'])}")
    if a["end"]:
        lines.append(f"Свет вернут: до {short_time(a['end'])} (ориентировочно)")
    if EMERGENCY in a["sub_type"]:
        lines.append("⚠️ Графики отключений сейчас не действуют, время восстановления может меняться.")
    return "\n".join(lines)


def diff_address(old_a, new_a):
    if not old_a:
        return [f"{address_label()} (очередь {queue_names(new_a)})\n{address_status(new_a)}"]
    blocks = []
    if old_a.get("queues") != new_a["queues"]:
        blocks.append(f"🔀 Дом перевели в другую очередь: было {queue_names(old_a)} → стало {queue_names(new_a)}")
    if any(old_a.get(k) != new_a[k] for k in OUTAGE_KEYS):
        lines = [address_label()]
        only_end_changed = (has_outage(old_a) and has_outage(new_a)
                            and all(old_a.get(k) == new_a[k] for k in ("sub_type", "start", "type")))
        if only_end_changed:
            lines.append(f"✏️ Изменилось время восстановления: было до {short_time(old_a['end'])}, "
                         f"теперь до {short_time(new_a['end'])}")
        lines.append(address_status(new_a))
        blocks.append("\n".join(lines))
    return blocks


# ---------- Telegram ----------

def tg(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def send(text):
    chunks, buf = [], ""
    for block in text.split("\n\n"):
        if len(buf) + len(block) + 2 > 3900 and buf:
            chunks.append(buf)
            buf = ""
        buf = f"{buf}\n\n{block}" if buf else block
    if buf:
        chunks.append(buf)
    for chunk in chunks:
        if DRY_RUN:
            print("----- сообщение -----\n" + chunk)
        else:
            tg("sendMessage", chat_id=CHAT_ID, text=chunk, disable_web_page_preview="true")


# ---------- основной цикл ----------

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


# ---------- напоминания по графику ----------

def outage_windows(snap, groups):
    """Интервалы отключений по почасовому графику (fact) как [начало, конец, вид] в секундах epoch.
    Соседние дни склеиваются, так что отключение через полночь — один интервал."""
    slots = {}
    for ts, day in snap.get("days", {}).items():
        for g in groups:
            halves = []
            for v in day.get(g) or []:
                halves.extend(HALVES.get(v, (None, None)))
            for i, kind in enumerate(halves):
                if kind:
                    t = int(ts) + i * 1800
                    if slots.get(t) != "off":  # "точно нет света" важнее, чем "возможно"
                        slots[t] = kind
    windows = []
    for t in sorted(slots):
        if windows and windows[-1][1] == t and windows[-1][2] == slots[t]:
            windows[-1][1] = t + 1800
        else:
            windows.append([t, t + 1800, slots[t]])
    return windows


def clock(t, now):
    d = datetime.fromtimestamp(t, KYIV)
    same_day = d.date() == datetime.fromtimestamp(now, KYIV).date()
    return f"{d:%H:%M}" if same_day else f"{d:%H:%M} ({d:%d.%m})"


def reminders(state, snap, now):
    """Напоминания за REMIND_BEFORE минут до начала и конца отключений по графику.
    Каждое событие напоминается один раз; если график сдвинулся, новое время — новое событие."""
    groups = selected_groups(snap)
    if REMIND_BEFORE <= 0 or not snap.get("days") or not groups or len(groups) > REMIND_MAX_QUEUES:
        return []
    known_until = max(int(ts) for ts in snap["days"]) + 48 * 1800  # дальше графика ещё нет
    lead = REMIND_BEFORE * 60
    sent = set(state.get("reminded", []))
    queues = ", ".join(g.replace("GPV", "") for g in groups)
    addr = snap.get("address") or {}
    emergency = EMERGENCY in (addr.get("sub_type") or "")
    msgs = []
    for start, end, kind in outage_windows(snap, groups):
        events = [("start", start)]
        if kind == "off" and end < known_until:  # конец в полночь без графика на завтра не знаем
            events.append(("end", end))
        for event, t in events:
            key = f"{event}:{kind}:{t}"
            if key in sent or not (t - lead <= now < t):
                continue
            sent.add(key)
            mins = max(1, round((t - now) / 60))
            if event == "start" and kind == "off":
                until = f" до {clock(end, now)}" if end < known_until else ""
                msgs.append(f"⏰ Через {mins} мин, в {clock(t, now)}, по графику отключат свет{until} (очередь {queues})")
            elif event == "start":
                msgs.append(f"⏰ Через {mins} мин, в {clock(t, now)}, возможно отключение до {clock(end, now)} (очередь {queues})")
            else:
                msgs.append(f"💡 Через {mins} мин, в {clock(t, now)}, по графику должны включить свет (очередь {queues})")
    if msgs and emergency:
        msgs.append("⚠️ Сейчас действуют экстренные отключения: графики могут не соблюдаться.")
    state["reminded"] = sorted(k for k in sent if int(k.rsplit(":", 1)[1]) > now - 86400)
    return msgs


def main():
    if not DRY_RUN and not (TOKEN and CHAT_ID):
        sys.exit("Нужны переменные TELEGRAM_TOKEN и CHAT_ID")
    state = load_state()
    old = state.get("snapshot", {})

    try:
        fact, preset, addr_res = fetch()
        new = parse(fact, preset)
    except Exception as e:  # noqa: BLE001
        fails = state.get("fails", 0)
        print(f"Ошибка проверки: {e}", file=sys.stderr)
        msgs = reminders(state, old, time.time()) if old else []  # напоминаем по последнему известному графику
        if fails < FAIL_ALERT_AFTER:
            state["fails"] = fails + 1
            if state["fails"] == FAIL_ALERT_AFTER:
                msgs.append(f"❗️ Не удаётся получить график с сайта ДТЭК уже {FAIL_ALERT_AFTER} проверки подряд.\n"
                            f"Ошибка: {e}\nСообщу, когда заработает.")
        if msgs:
            send("\n\n".join(msgs))
        save_state(state)
        return

    messages = []
    if state.get("fails", 0) >= FAIL_ALERT_AFTER:
        messages.append("✅ Сайт ДТЭК снова доступен, слежу дальше.")
    state["fails"] = 0

    old_addr = old.get("address")
    addr_ok = addr_res is not None and "ok" in addr_res
    addr_msgs = handle_address(state, old_addr, addr_res)
    # Если адрес сейчас проверить не удалось, помним последний известный статус и очередь.
    new["address"] = addr_res["ok"] if addr_ok else (old_addr if addr_res is not None else None)

    days = [ts for ts in sorted(new["days"], key=int) if int(ts) >= int(new["today"] or 0)]
    if not old:
        intro = "🤖 Мониторинг графиков ДТЭК запущен. Пришлю сообщение при любом изменении."
        messages.append(intro)
        messages.extend(addr_msgs)
        messages.extend(full_day(new, ts, selected_groups(new)) for ts in days)
    else:
        messages.extend(addr_msgs)
        if addr_ok and old_addr and old_addr.get("queues") != new["address"]["queues"]:
            messages.extend(full_day(new, ts, selected_groups(new)) for ts in days)
        messages.extend(diff(old, new))

    if messages:
        updated = f"Обновлено ДТЭК: график {new['update']}"
        if addr_ok and new["address"].get("updated"):
            updated += f", по адресу {new['address']['updated']}"
        send("\n\n".join(messages) + f"\n\n{updated}\n{URL}")

    # Напоминания идут отдельным коротким сообщением, уже по свежему графику.
    remind = reminders(state, new, time.time())
    if remind:
        send("\n\n".join(remind))

    state["snapshot"] = new
    # Раз в месяц state.json меняется даже без изменений графика:
    # GitHub отключает расписание в репозиториях без активности 60 дней.
    state["month"] = datetime.now(KYIV).strftime("%Y-%m")
    save_state(state)


def handle_address(state, old_addr, addr_res):
    """Сообщения о статусе по адресу и об ошибках его проверки."""
    if addr_res is None:  # адрес не задан
        state.pop("addr_error", None)
        state["addr_fails"] = 0
        return []
    if "ok" in addr_res:
        msgs = []
        if state.get("addr_fails", 0) >= ADDR_FAIL_ALERT_AFTER:
            msgs.append("✅ Проверка статуса по адресу снова работает.")
        state["addr_fails"] = 0
        state.pop("addr_error", None)
        return msgs + diff_address(old_addr, addr_res["ok"])
    if "config_error" in addr_res:
        err = addr_res["config_error"]
        if state.get("addr_error") == err:
            return []
        state["addr_error"] = err
        return [f"❗️ Не могу найти адрес из настроек: {err}\n"
                f"Проверьте ADDRESS_CITY, ADDRESS_STREET и ADDRESS_HOUSE в .env: пишите точно как на сайте."]
    fails = state.get("addr_fails", 0)
    if fails >= ADDR_FAIL_ALERT_AFTER:
        return []
    state["addr_fails"] = fails + 1
    if state["addr_fails"] < ADDR_FAIL_ALERT_AFTER:
        return []
    return [f"❗️ Уже ~30 минут не удаётся проверить статус по адресу: {addr_res['error']}\n"
            f"Изменения графика по очереди продолжаю присылать. Сообщу, когда проверка заработает."]


def print_chat_id():
    if not TOKEN:
        sys.exit("Сначала задайте TELEGRAM_TOKEN")
    res = tg("getUpdates")
    chats = {(u.get("message") or {}).get("chat", {}).get("id") for u in res.get("result", [])}
    chats.discard(None)
    if not chats:
        print("Напишите своему боту любое сообщение в Telegram и запустите команду ещё раз.")
    for c in chats:
        print("CHAT_ID =", c)


if __name__ == "__main__":
    print_chat_id() if "--chat-id" in sys.argv else main()
