# -*- coding: utf-8 -*-
"""
Бот «Світло»: стежить за сайтами Миколаївобленерго і пише в Telegram
про відключення за вашими адресами.

  off.energy.mk.ua              — черги ГПВ / ГАВ / СГАВ і погодинний графік
  energy.mk.ua/vidklyuchennya   — планові ремонти, аварії

Запуск:
  py svitlo.py            — працює постійно, перевіряє кожні N хвилин
  py svitlo.py --once     — одна перевірка і вихід (для Планувальника / GitHub)
  py svitlo.py --test     — надіслати пробне повідомлення в Telegram
  py svitlo.py --reset    — забути все збережене (наступна перевірка = як перша)

Тільки стандартна бібліотека Python 3.9+, нічого ставити не треба.
"""
import configparser
import datetime as dt
import json
import os
import sys
import time
import urllib.error
import urllib.request

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # немає бази часових поясів — грубий запасний варіант
    KYIV = dt.timezone(dt.timedelta(hours=2))

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.ini")
SECRET = os.path.join(HERE, "secret.ini")      # токен — окремо, не йде на GitHub
ADDRESSES = os.path.join(HERE, "addresses.ini")  # адреси — теж не йдуть на GitHub
STATE = os.path.join(HERE, os.environ.get("STATE_FILE", "state.json"))
LOG = os.path.join(HERE, "svitlo.log")

Q_API = "https://off.energy.mk.ua/api/"
R_API = "https://www.energy.mk.ua/outage/api/v1/"
HEADERS = {"User-Agent": "Mozilla/5.0 (svitlo-monitor)",
           "Accept": "application/json", "Content-Type": "application/json"}

FAIL_ALERT_AFTER = 3          # скільки невдалих перевірок поспіль до попередження
REPAIR_DAYS_AHEAD = 45        # на скільки днів уперед дивитись ремонти
TYPE_NAMES = {"PLAN": "🔧 Планове відключення",
              "AVARIYA": "⚡ Аварійне відключення",
              "GAO": "Графік відключень"}

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- утиліти
def log(msg):
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    print(line)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if os.path.getsize(LOG) > 2_000_000:          # не даємо логу розростись
            with open(LOG, encoding="utf-8") as f:
                tail = f.readlines()[-3000:]
            with open(LOG, "w", encoding="utf-8") as f:
                f.writelines(tail)
    except OSError:
        pass


def http(url, data=None, timeout=30):
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def as_list(x):
    """API іноді віддає список, а іноді словник {"0": {...}, "1": {...}}."""
    if isinstance(x, dict):
        return list(x.values())
    return x or []


def utc(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace(".000000", ""))


def local(s):
    return utc(s).astimezone(KYIV)


def fmt_dt(d):
    return f"{d:%d.%m} {d:%H:%M}"


def norm(s):
    return " ".join(str(s).lower().replace("’", "'").replace("ʼ", "'").split())


def find_one(items, key, wanted, what):
    """Знайти елемент списку за назвою: спершу точний збіг, потім частковий."""
    w = norm(wanted)
    exact = [x for x in items if norm(x[key]) == w]
    if len(exact) == 1:
        return exact[0]
    part = [x for x in items if w in norm(x[key])]
    if len(part) == 1:
        return part[0]
    cand = part or [x for x in items if w[:4] in norm(x[key])]
    hint = ", ".join(str(x[key]) for x in cand[:15]) or "нічого схожого"
    many = "знайдено кілька" if len(part) > 1 else "не знайдено"
    raise LookupError(f"{what} «{wanted}»: {many}. Варіанти: {hint}")


# ---------------------------------------------------------------- налаштування
def read_config():
    cp = configparser.ConfigParser(inline_comment_prefixes=(";",))
    cp.optionxform = str
    with open(CONFIG, encoding="utf-8-sig") as f:
        cp.read_file(f)
    for extra in (SECRET, ADDRESSES):
        if os.path.exists(extra):
            with open(extra, encoding="utf-8-sig") as f:
                cp.read_file(f)
    if os.environ.get("ADDRESSES"):            # у хмарі — із GitHub Secrets
        cp.read_string(os.environ["ADDRESSES"])
    tg = cp["telegram"] if cp.has_section("telegram") else {}
    token = os.environ.get("TG_TOKEN") or tg.get("token", "").strip()
    chats = os.environ.get("TG_CHAT_ID") or tg.get("chat_id", "")
    chats = [c.strip() for c in chats.split(",") if c.strip()]
    interval = 5
    if cp.has_section("налаштування"):
        interval = max(1, cp["налаштування"].getint("інтервал_хв", 5))
    addrs = []
    for sec in cp.sections():
        if sec in ("telegram", "налаштування"):
            continue
        s = cp[sec]
        need = ["дільниця", "населений_пункт", "вулиця", "будинок"]
        if not all(s.get(k, "").strip() for k in need):
            continue
        addrs.append({"name": sec, **{k: s[k].strip() for k in need}})
    return token, chats, interval, addrs


def load_state():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)


# ---------------------------------------------------------------- Telegram
def tg_send(token, chats, text):
    if not token or not chats:
        print("\n----- ПОВІДОМЛЕННЯ (Telegram не налаштовано) -----\n"
              + text + "\n" + "-" * 50)
        return True
    ok = True
    for chat in chats:
        try:
            http(f"https://api.telegram.org/bot{token}/sendMessage",
                 {"chat_id": chat, "text": text,
                  "disable_web_page_preview": True})
        except Exception as e:
            log(f"Telegram: не вдалося надіслати ({e})")
            ok = False
    return ok


def flush(token, chats, st):
    """Надіслати накопичені повідомлення; невідправлені лишаються на потім."""
    left = []
    for m in st.get("pending", []):
        if left or not tg_send(token, chats, m):
            left.append(m)
    st["pending"] = left[-50:]


# ---------------------------------------------------------------- адреса → id
def resolve(a, cache):
    key = "|".join(a[k] for k in ("дільниця", "населений_пункт", "вулиця", "будинок"))
    if cache.get("key") == key and cache.get("house_id"):
        return cache
    fil = find_one(http(Q_API + "addr/filii"), "fullname", a["дільниця"], "Дільниця")
    ns = find_one(as_list(http(Q_API + f"addr/filii/{fil['idfilial']}/ns")),
                  "naznaspunkt", a["населений_пункт"], "Населений пункт")
    ns_id = ns.get("idnaspunkt") or next(v for k, v in ns.items() if k.startswith("id"))
    st = find_one(as_list(http(Q_API + f"addr/ns/{ns_id}/street")),
                  "nazstreet", a["вулиця"], "Вулиця")
    dom = find_one(as_list(http(Q_API + f"addr/street/{st['idstreet']}/dom")),
                   "nazdom", a["будинок"], "Будинок")
    return {"key": key, "branch": fil["idfilial"], "house_id": dom["iddom"],
            "title": f"{ns['naznaspunkt'].strip()}, {st['nazstreet'].strip()}, "
                     f"{dom['nazdom'].strip()}"}


# ---------------------------------------------------------------- графік ГПВ
_slots = {}


def time_slots():
    if not _slots:
        for t in http(Q_API + "schedule/time-series"):
            _slots[t["id"]] = (t["start"][:5], t["end"][:5])
    return _slots


def gpv_schedule(queue_id, active):
    """{ 'дд.мм': 'текст графіка' } для черги ГПВ."""
    slots = time_slots()
    out = {}
    for sch in active:
        day = local(sch["from"]) + dt.timedelta(hours=1)   # з запасом на 23:00/00:00
        day_key = f"{day:%Y-%m-%d}"
        kinds = {}
        for s in sch.get("series", []):
            if s.get("outage_queue_id") == queue_id:
                kinds[s["time_series_id"]] = s.get("type")
        lines = []
        cur = None
        for sid in sorted(slots, key=lambda i: slots[i][0]):
            k = kinds.get(sid)
            cat = ("off" if k in ("OFF", "SURE_OFF") else
                   "maybe" if k == "PROBABLY_OFF" else None)
            start, end = slots[sid]
            end = "24:00" if end == "00:00" else end
            if cur and cur[0] == cat and cur[2] == start:
                cur[2] = end
            else:
                if cur and cur[0]:
                    lines.append(cur)
                cur = [cat, start, end]
        if cur and cur[0]:
            lines.append(cur)
        if lines:
            # зводимо сусідні шматки «можливо + точно + можливо» в одне відключення
            blocks = []
            for seg in lines:
                if blocks and blocks[-1][-1][2] == seg[1]:
                    blocks[-1].append(seg)
                else:
                    blocks.append([seg])
            rows = []
            for b in blocks:
                a, z = b[0][1], b[-1][2]
                sure = [s for s in b if s[0] == "off"]
                if not sure:
                    rows.append(f"🟡 {a}–{z} (можливе відключення)")
                elif len(b) == 1:
                    rows.append(f"🔴 {a}–{z}")
                else:
                    rows.append(f"🔴 {a}–{z}  (точно без світла "
                                f"{sure[0][1]}–{sure[-1][2]})")
            sure_h = sum(_minutes(z) - _minutes(a) for c, a, z in lines if c == "off") / 60
            all_h = sum(_minutes(z) - _minutes(a) for c, a, z in lines) / 60
            text = "\n".join(rows)
            text += (f"\nБез світла: {sure_h:g}–{all_h:g} год" if all_h != sure_h
                     else f"\nБез світла: {sure_h:g} год")
        else:
            text = "🟢 відключень не заплановано"
        out[day_key] = text
    return out


def _minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


# ---------------------------------------------------------------- перевірка адреси
def check_address(a, ast, shared, first):
    """Повертає список повідомлень; оновлює ast (стан цієї адреси)."""
    msgs = []
    ast["ids"] = resolve(a, ast.get("ids", {}))
    ids = ast["ids"]
    head = f"📍 {a['name']}: {ids['title']}"
    now = dt.datetime.now(dt.timezone.utc)

    # --- 1. до яких черг належить будинок + чи увімкнено ГАВ/СГАВ
    qs = http(Q_API + f"addr/dom/{ids['house_id']}/outage-queue")
    queues = {}
    for q in qs:
        queues[q["outageType"]["name"]] = {"id": q["outage"]["id"],
                                           "name": q["outage"]["name"],
                                           "on": q["outage"].get("enabled") == 1}
    old_q = ast.get("queues")
    if first or old_q is None:
        if queues:
            msgs.append(head + "\nВаші черги: " + ", ".join(
                f"{t} {v['name']}" for t, v in sorted(queues.items())))
        else:
            msgs.append(head + "\n⚠️ Адреса відсутня в графіках черг.")
    else:
        if {t: v["name"] for t, v in queues.items()} != \
           {t: v["name"] for t, v in old_q.items()}:
            msgs.append(head + "\n🔄 Змінилась черга: " + ", ".join(
                f"{t} {v['name']}" for t, v in sorted(queues.items())))
    for t, v in queues.items():
        if t == "ГПВ":
            continue
        was = (old_q or {}).get(t, {}).get("on", False)
        if v["on"] and not was:
            msgs.append(head + f"\n🚨 Застосовано {t}! Ваша черга {v['name']} — "
                               "зараз під відключенням.")
        elif was and not v["on"]:
            msgs.append(head + f"\n✅ {t} черга {v['name']} — скасовано.")
    ast["queues"] = queues

    # --- 2. погодинний графік ГПВ на сьогодні/завтра
    if "ГПВ" in queues:
        q = queues["ГПВ"]
        sched = gpv_schedule(q["id"], shared["active"])
        old_s = ast.get("sched", {})
        today = f"{dt.datetime.now(KYIV):%Y-%m-%d}"
        for day, text in sorted(sched.items()):
            if day < today or old_s.get(day) == text:
                continue
            d = dt.date.fromisoformat(day)
            label = "сьогодні" if day == today else "завтра" \
                if d == dt.date.fromisoformat(today) + dt.timedelta(days=1) else ""
            verb = "оновлено" if day in old_s else "опубліковано"
            msgs.append(head + f"\n📅 Графік ГПВ {q['name']} на {d:%d.%m} {label} "
                               f"({verb}):\n{text}")
        # тримаємо лише актуальні дні
        ast["sched"] = {k: v for k, v in {**old_s, **sched}.items() if k >= today}

    # --- 3. ремонти та аварії (energy.mk.ua/vidklyuchennya)
    body = {"page": 1, "perPage": 100,
            "from": int(now.timestamp()) - 12 * 3600,
            "to": int(now.timestamp()) + REPAIR_DAYS_AHEAD * 86400,
            "branch": ids["branch"], "house_id": ids["house_id"]}
    data = http(R_API + "outage", body).get("data", [])
    cur = {}
    for o in data:
        if o.get("type") == "GAO":          # погодинні графіки вже є в п.2
            continue
        if utc(o["finish_at"]) < now:
            continue
        cur[str(o["id"])] = {"type": o.get("type"), "start": o["start_at"],
                             "finish": o["finish_at"],
                             "reason": (o.get("reason") or "").strip()}
    old_o = ast.get("outages", {})
    for oid, o in sorted(cur.items(), key=lambda x: x[1]["start"]):
        prev = old_o.get(oid)
        if prev == o:
            continue
        kind = TYPE_NAMES.get(o["type"], f"Відключення ({o['type']})")
        when = f"з {fmt_dt(local(o['start']))} до {fmt_dt(local(o['finish']))}"
        reason = f"\nПричина: {o['reason']}" if o["reason"] else ""
        tag = "" if prev is None else " (змінено)"
        msgs.append(head + f"\n{kind}{tag}\n{when}{reason}")
    for oid, o in old_o.items():
        if oid not in cur and utc(o["start"]) > now:
            msgs.append(head + "\n✅ Знято з сайту (скасовано?): "
                        f"{TYPE_NAMES.get(o['type'], o['type'])} "
                        f"{fmt_dt(local(o['start']))}–{fmt_dt(local(o['finish']))}")
    ast["outages"] = cur
    if first and not cur:
        msgs.append(head + "\nПланових ремонтів і аварій найближчим часом немає.")
    return msgs


# ---------------------------------------------------------------- один прохід
def run_once():
    token, chats, interval, addrs = read_config()
    st = load_state()
    if not addrs:
        log("Немає жодної заповненої адреси (addresses.ini / ADDRESSES).")
        return interval
    st.setdefault("addr", {})
    errors = []
    try:
        shared = {"active": http(Q_API + "v2/schedule/active")}
    except Exception as e:
        shared = {"active": []}
        errors.append(f"графік черг: {e}")
    for a in addrs:
        ast = st["addr"].setdefault(a["name"], {})
        first = not ast.get("done_first")
        try:
            msgs = check_address(a, ast, shared, first)
            ast["done_first"] = True
            if first and msgs:
                msgs[0] = "👋 Бот «Світло» стежить за адресою.\n" + msgs[0]
            st.setdefault("pending", []).extend(msgs)
            log(f"{a['name']}: ок, нових повідомлень {len(msgs)}")
        except LookupError as e:          # помилка в адресі — пишемо одразу
            if ast.get("bad_addr") != str(e):
                st.setdefault("pending", []).append(
                    f"❗ Адреса [{a['name']}] у config.ini: {e}")
                ast["bad_addr"] = str(e)
            log(f"{a['name']}: адресу не знайдено (подробиці — у Telegram)")
            continue
        except Exception as e:
            errors.append(f"{a['name']}: {e}")
        else:
            ast.pop("bad_addr", None)

    # Попередження, якщо сайти довго не читаються
    if errors:
        st["fails"] = st.get("fails", 0) + 1
        log("ПОМИЛКА: " + " | ".join(errors))
        if st["fails"] == FAIL_ALERT_AFTER:
            st.setdefault("pending", []).append(
                "⚠️ Не вдається прочитати сайт Миколаївобленерго вже "
                f"{FAIL_ALERT_AFTER} перевірки поспіль.\n" + "\n".join(errors)[:800])
    else:
        if st.get("fails", 0) >= FAIL_ALERT_AFTER:
            st.setdefault("pending", []).append("✅ Сайт знову читається, стежу далі.")
        st["fails"] = 0

    flush(token, chats, st)
    save_state(st)
    return interval


def main():
    args = sys.argv[1:]
    if "--reset" in args:
        if os.path.exists(STATE):
            os.remove(STATE)
        print("Збережений стан очищено.")
        return
    if "--test" in args:
        token, chats, _, _ = read_config()
        ok = tg_send(token, chats, "✅ Тест: бот «Світло» на зв'язку.")
        print("Надіслано." if ok and token else "Не надіслано — перевірте token/chat_id.")
        return
    if "--once" in args:
        run_once()
        return
    log("Старт. Зупинити: Ctrl+C або закрити вікно.")
    while True:
        try:
            interval = run_once()
        except Exception as e:
            log(f"Неочікувана помилка: {e}")
            interval = 5
        time.sleep(interval * 60)


if __name__ == "__main__":
    main()
