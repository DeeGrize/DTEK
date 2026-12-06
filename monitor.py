#!/usr/bin/env python3
"""Следит за графиками отключений ДТЭК (dtek-oem.com.ua) и шлёт изменения в Telegram.

Запускается по расписанию (GitHub Actions). Состояние хранится в state.json.

Переменные окружения:
  TELEGRAM_TOKEN  токен бота от @BotFather
  CHAT_ID         ваш chat_id (узнать: python3 monitor.py --chat-id)
  GROUPS          очереди через запятую, например "3.2,4.1"; пусто = все 12
  DRY_RUN=1       печатать сообщения в консоль вместо отправки
"""
import http.cookiejar
import json
import os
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

def fetch_site():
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
    return extract(html, "fact"), extract(html, "preset")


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
    try:
        return fetch_site()
    except Exception as e:  # noqa: BLE001
        print(f"Сайт напрямую недоступен ({e}), беру данные из зеркала", file=sys.stderr)
    return fetch_mirror()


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
    raw = os.environ.get("GROUPS", "").strip()
    all_groups = sorted({g for day in snap["days"].values() for g in day} | set(snap["plan"]))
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


def main():
    if not DRY_RUN and not (TOKEN and CHAT_ID):
        sys.exit("Нужны переменные TELEGRAM_TOKEN и CHAT_ID")
    state = load_state()
    old = state.get("snapshot", {})

    try:
        new = parse(*fetch())
    except Exception as e:  # noqa: BLE001
        fails = state.get("fails", 0)
        print(f"Ошибка проверки: {e}", file=sys.stderr)
        if fails < FAIL_ALERT_AFTER:
            state["fails"] = fails + 1
            if state["fails"] == FAIL_ALERT_AFTER:
                send(f"❗️ Не удаётся получить график с сайта ДТЭК уже {FAIL_ALERT_AFTER} проверки подряд.\n"
                     f"Ошибка: {e}\nСообщу, когда заработает.")
            save_state(state)
        return

    messages = []
    if state.get("fails", 0) >= FAIL_ALERT_AFTER:
        messages.append("✅ Сайт ДТЭК снова доступен, слежу дальше.")
    state["fails"] = 0

    if not old:
        groups = selected_groups(new)
        days = [ts for ts in sorted(new["days"], key=int) if int(ts) >= int(new["today"] or 0)]
        messages.append("🤖 Мониторинг графиков ДТЭК запущен. Пришлю сообщение при любом изменении.\n\n"
                        + "\n\n".join(full_day(new, ts, groups) for ts in days))
    else:
        messages.extend(diff(old, new))

    if messages:
        footer = f"\n\nОбновлено на сайте: {new['update']}\n{URL}"
        send("\n\n".join(messages) + footer)

    state["snapshot"] = new
    # Раз в месяц state.json меняется даже без изменений графика:
    # GitHub отключает расписание в репозиториях без активности 60 дней.
    state["month"] = datetime.now(KYIV).strftime("%Y-%m")
    save_state(state)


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
