"""
Бот: следит за графиком отключений ДТЭК Одесские электросети по одному адресу
и присылает его в Telegram, когда график меняется.

Запускается по расписанию из GitHub Actions (см. .github/workflows/check.yml).
Настройки берутся из секретов репозитория:
  TG_TOKEN     — токен бота от @BotFather (обязательно)
  TG_CHAT_ID   — ваш chat id (необязательно: бот найдёт его сам, если вы написали ему /start)
  DTEK_CITY    — населённый пункт, как на сайте (по умолчанию «м. Одеса»)
  DTEK_STREET  — улица, как на сайте, например «вул. Педагогічна»
  DTEK_HOUSE   — номер дома, как на сайте, например «21/1»
"""
import asyncio
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://www.dtek-oem.com.ua/ua/shutdowns"
KYIV = ZoneInfo("Europe/Kyiv")
STATE_FILE = Path(__file__).with_name("state.json")

TOKEN = os.environ.get("TG_TOKEN", "").strip()
CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
CITY = os.environ.get("DTEK_CITY", "").strip() or "м. Одеса"
STREET = os.environ.get("DTEK_STREET", "").strip()
HOUSE = os.environ.get("DTEK_HOUSE", "").strip()

# Значения ячеек в данных сайта (DisconSchedule.fact)
#   yes — свет есть; no — света нет; first/second — нет первые/вторые 30 мин;
#   maybe/mfirst/msecond — возможное отключение
OFF_HALVES = {
    "yes": (False, False), "no": (True, True),
    "first": (True, False), "second": (False, True),
}
MAYBE_HALVES = {"maybe": (True, True), "mfirst": (True, False), "msecond": (False, True)}


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip().lower()


# ───────────────────────── Telegram ─────────────────────────

def tg(method: str, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def send(chat_id: str, text: str):
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
       disable_web_page_preview="true")


def read_incoming(state: dict) -> list[str]:
    """Читает новые сообщения боту. Возвращает chat id тех, кто написал (им ответим графиком)."""
    params = {"timeout": 0}
    if state.get("tg_offset"):
        params["offset"] = state["tg_offset"]
    try:
        res = tg("getUpdates", **params)
    except Exception as e:  # не критично
        print("getUpdates failed:", e)
        return []
    askers = []
    for upd in res.get("result", []):
        state["tg_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        chat = str((msg.get("chat") or {}).get("id", ""))
        if chat:
            askers.append((chat, (msg.get("text") or "").strip().lower()))
    return askers


# ───────────────────────── Сайт ДТЭК ─────────────────────────

async def pick_from_autocomplete(page, label: str, typed: str, wanted: str):
    box = page.get_by_role("textbox", name=label)
    await box.wait_for(state="visible")
    for _ in range(20):  # ждём, пока поле станет активным
        if await box.is_enabled():
            break
        await page.wait_for_timeout(300)
    await box.click()
    await box.fill("")
    await box.press_sequentially(typed, delay=120)
    wrapper = box.locator("xpath=..")
    target = norm(wanted)
    for _ in range(30):
        items = wrapper.locator("xpath=.//*[not(self::input)]")
        n = await items.count()
        match = None
        for i in range(n):
            el = items.nth(i)
            try:
                if norm(await el.inner_text()) == target:
                    match = el  # берём самый глубокий подходящий элемент
            except Exception:
                pass
        if match is not None:
            await match.click()
            await page.wait_for_timeout(800)
            return
        await page.wait_for_timeout(500)
    raise RuntimeError(f"На сайте не нашёлся вариант «{wanted}» в поле «{label}»")


def strip_prefix(s: str) -> str:
    # «м. Одеса» -> «Одеса», «вул. Педагогічна» -> «Педагогічна»
    return re.sub(r"^\s*[\w']+\.\s*", "", s)


async def fetch_schedule() -> dict:
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(
            locale="uk-UA", timezone_id="Europe/Kyiv",
            viewport={"width": 1280, "height": 1600},
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        )
        page = await ctx.new_page()
        await page.goto(URL, wait_until="domcontentloaded", timeout=90_000)
        await page.wait_for_timeout(3000)

        # закрываем всплывающее окно, если есть
        try:
            await page.get_by_role("button", name="Close modal").click(timeout=3000)
        except Exception:
            pass

        await pick_from_autocomplete(page, "Введіть нас. пункт", strip_prefix(CITY), CITY)
        await pick_from_autocomplete(page, "Введіть вулицю", strip_prefix(STREET), STREET)
        await pick_from_autocomplete(page, "Номер будинку", HOUSE, HOUSE)

        await page.get_by_text(re.compile(r"Черга\s*\d")).first.wait_for(timeout=30_000)
        await page.wait_for_timeout(1500)
        body = await page.inner_text("body")
        m = re.search(r"Черга\s*([\d.]+)", body)
        group = m.group(1).rstrip(".") if m else None
        upd = re.search(r"оновлення інформації на графіку:\s*([\d.:\s]+)", body)
        updated = upd.group(1).strip() if upd else ""

        days = await read_from_js(page, group)
        if not days:
            days = await read_from_table(page)
        await browser.close()

    if not days:
        raise RuntimeError("Не удалось прочитать график со страницы")
    return {"group": group, "updated": updated, "days": days}


async def read_from_js(page, group) -> dict:
    """Основной способ: данные графика, которые страница держит в DisconSchedule.fact."""
    if not group:
        return {}
    fact = await page.evaluate(
        "() => (typeof DisconSchedule !== 'undefined' && DisconSchedule && DisconSchedule.fact)"
        " ? DisconSchedule.fact : null")
    if not fact or not isinstance(fact.get("data"), dict):
        return {}
    key = f"GPV{group}"
    days = {}
    for ts, groups in fact["data"].items():
        hours = (groups or {}).get(key)
        if not hours:
            continue
        date = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(KYIV).date().isoformat()
        days[date] = [hours.get(str(h), "yes") for h in range(1, 25)]
    return days


async def read_from_table(page) -> dict:
    """Запасной способ: читаем таблицы графика по классам ячеек."""
    days = {}
    tabs = page.get_by_text(re.compile(r"^на (сьогодні|завтра)"))
    for i in range(await tabs.count()):
        tab = tabs.nth(i)
        label = await tab.inner_text()
        dm = re.search(r"(\d{2})\.(\d{2})\.(\d{2})", label)
        if not dm:
            continue
        date = f"20{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
        await tab.click()
        await page.wait_for_timeout(1000)
        rows = await page.evaluate(r"""() => {
            const out = {};
            document.querySelectorAll('tr').forEach(tr => {
              const td = tr.querySelectorAll('td');
              if (td.length < 2) return;
              const m = td[0].innerText.trim().match(/^(\d{2})-(\d{2})$/);
              if (!m || !tr.offsetParent) return;   // только видимая таблица
              out[+m[1]] = td[1].className || '';
            });
            return out; }""")
        cells = []
        for h in range(24):
            cls = (rows.get(str(h)) or rows.get(h) or "").lower()
            if "maybe" in cls:
                cells.append("maybe")
            elif "first" in cls:
                cells.append("first")
            elif "second" in cls:
                cells.append("second")
            elif "scheduled" in cls and "non" not in cls:
                cells.append("no")
            else:
                cells.append("yes")
        days[date] = cells
    return days


# ───────────────────────── Текст сообщения ─────────────────────────

def intervals(cells: list[str], table: dict) -> list[str]:
    slots = []
    for v in cells:
        a, b = table.get(v, (False, False))
        slots += [a, b]
    out, start = [], None
    for i, off in enumerate(slots + [False]):
        if off and start is None:
            start = i
        elif not off and start is not None:
            out.append(f"{start // 2:02d}:{start % 2 * 30:02d}–{i // 2:02d}:{i % 2 * 30:02d}")
            start = None
    return out


def format_message(data: dict, changed: set[str], header: str) -> str:
    wd = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
    lines = []
    today = datetime.now(KYIV).date().isoformat()
    for date in sorted(d for d in data["days"] if d >= today):
        cells = data["days"][date]
        d = datetime.fromisoformat(date)
        mark = " 🆕" if date in changed else ""
        if lines:
            lines.append("")
        lines.append(f"📅 <b>{d:%d.%m} ({wd[d.weekday()]})</b>{mark}")
        off = intervals(cells, OFF_HALVES)
        maybe = intervals(cells, MAYBE_HALVES)
        if not off and not maybe:
            lines.append("🟢 відключень не заплановано")
        for s in off:
            lines.append(f"🔴 {s}")
        for s in maybe:
            lines.append(f"🟡 можливо {s}")
    if data.get("updated"):
        lines.append(f"\nОновлено на сайті: {data['updated']}")
    return "\n".join(lines)


def digest(cells) -> str:
    return hashlib.sha1(json.dumps(cells).encode()).hexdigest()[:12]


# ───────────────────────── Основной цикл ─────────────────────────

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")


async def main():
    if not TOKEN or not STREET or not HOUSE:
        sys.exit("Не заданы секреты TG_TOKEN, DTEK_STREET или DTEK_HOUSE")

    state = load_state()
    askers = read_incoming(state)

    # подписчики: все, кто писал боту (+ старый chat_id и секрет TG_CHAT_ID)
    chats = list(dict.fromkeys(
        state.get("chats", [])
        + ([state["chat_id"]] if state.get("chat_id") else [])
        + [c.strip() for c in CHAT_ID.split(",") if c.strip()]))
    state.pop("chat_id", None)

    want_now = set()
    for chat, text in askers:
        if text in ("/stop", "stop", "стоп"):
            if chat in chats:
                chats.remove(chat)
            try:
                send(chat, "Підписку скасовано. Щоб підписатися знову, напишіть /start")
            except Exception:
                pass
            want_now.discard(chat)
        else:
            if chat not in chats:
                chats.append(chat)
            want_now.add(chat)

    if not chats:
        state["chats"] = []
        save_state(state)
        sys.exit("Нет подписчиков: напишите боту /start в Telegram и запустите проверку ещё раз")

    data = await fetch_schedule()

    today = datetime.now(KYIV).date().isoformat()
    old = state.get("days", {})
    new = {d: digest(c) for d, c in data["days"].items() if d >= today}
    changed = {d for d, h in new.items() if old.get(d) != h}
    first_run = not old

    def deliver(targets, text):
        for chat in targets:
            try:
                send(chat, text)
            except urllib.error.HTTPError as e:
                print("Не удалось отправить в чат:", e.code)
                if e.code in (400, 403):  # бота заблокировали или чат удалён
                    chats.remove(chat)
            except Exception as e:
                print("Не удалось отправить:", e)

    if changed or data.get("group") != state.get("group"):
        deliver(list(chats), format_message(data, set() if first_run else changed, ""))
        print("Отправлено: график изменился", sorted(changed))
        want_now.clear()
    else:
        print("Без изменений")

    # кто написал боту — получает текущий график
    deliver([c for c in want_now if c in chats], format_message(data, set(), ""))

    state["chats"] = chats

    state["days"] = new
    state["group"] = data.get("group")
    # раз в месяц меняем файл, чтобы GitHub не отключил расписание из‑за «неактивности»
    state["keepalive"] = datetime.now(KYIV).strftime("%Y-%m")
    save_state(state)


if __name__ == "__main__":
    asyncio.run(main())
