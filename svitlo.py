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
  py svitlo.py --once --dry — перевірка без відправки (друкує на екран)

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
LATE_OK = dt.timedelta(minutes=10)   # нагадування «О 14:00…» ще доречне до 14:10
TYPE_NAMES = {"PLAN": "🔧 Планове відключення",
              "AVARIYA": "⚡ Аварійне відключення",
              "GAO": "Графік відключень"}
DRY = False                   # --dry: нічого не слати, лише друкувати

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


# ---------------------------------------------------------------- утиліти
def log(msg):
    line = f"{dt.datetime.now(KYIV):%Y-%m-%d %H:%M:%S}  {msg}"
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


def now_kyiv():
    """Поточний час. Для перевірок можна підмінити: SVITLO_NOW=2026-12-14T13:50"""
    fake = os.environ.get("SVITLO_NOW")
    if fake:
        return dt.datetime.fromisoformat(fake).replace(tzinfo=KYIV)
    return dt.datetime.now(KYIV)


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


def hm(d):
    return f"{d:%H:%M}"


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
def parse_quiet(s):
    """'22:00-08:00' -> (time(22,0), time(8,0)); порожньо/ні -> None"""
    s = (s or "").strip().lower()
    if not s or s in ("ні", "нема", "немає", "0"):
        return None
    a, b = [x.strip() for x in s.replace("–", "-").split("-")]
    return dt.time.fromisoformat(a.zfill(5)), dt.time.fromisoformat(b.zfill(5))


def in_quiet(t, quiet):
    if not quiet:
        return False
    a, b = quiet
    x = t.time()
    return (a <= x or x < b) if a > b else (a <= x < b)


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
    st = cp["налаштування"] if cp.has_section("налаштування") else {}
    cfg = {"token": token, "chats": chats,
           "interval": max(1, int(st.get("інтервал_хв", 5) or 5)),
           "lead": dt.timedelta(minutes=int(st.get("нагадувати_за_хв", 15) or 0)),
           "quiet": parse_quiet(st.get("тиша", "22:00-08:00"))}
    addrs = []
    for sec in cp.sections():
        if sec in ("telegram", "налаштування", "хмара"):
            continue
        s = cp[sec]
        need = ["дільниця", "населений_пункт", "вулиця", "будинок"]
        # блок «лише черга»: черга = 4.1 (ГПВ), необов'язково гав = 3(Р), сгав = 2
        qonly = {t: s[k].strip() for t, k in
                 (("ГПВ", "черга"), ("ГАВ", "гав"), ("СГАВ", "сгав"))
                 if s.get(k, "").strip()}
        if not all(s.get(k, "").strip() for k in need) and not qonly:
            continue
        to = [c.strip() for c in s.get("кому", "").split(",") if c.strip()] or chats
        header = norm(s.get("заголовок", "так")) not in ("ні", "нi", "no", "0")
        quiet = parse_quiet(s["тиша"]) if "тиша" in s else cfg["quiet"]
        compact = norm(s.get("стиль", "")) in ("коротко", "коротко.", "мінімум")
        item = {"name": sec, "to": to, "header": header, "quiet": quiet,
                "compact": compact}
        if all(s.get(k, "").strip() for k in need):
            item.update({k: s[k].strip() for k in need})
        else:
            item["qonly"] = qonly
        addrs.append(item)
    cfg["addrs"] = addrs
    return cfg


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
    if DRY or not token or not chats:
        print("\n----- ПОВІДОМЛЕННЯ" + (f" → {len(chats)} отрим." if chats else "")
              + " -----\n" + text + "\n" + "-" * 50)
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


def queue_msg(st, to, text, until=None, key=None, alt=None, quiet="default"):
    """Додати повідомлення в чергу. key — нове з тим самим ключем замінює старе
    (щоб за ніч не накопичилось 3 версії одного графіка). alt — текст на випадок,
    коли попередню версію люди ще не бачили (тоді «зміни» не мають сенсу).
    quiet — тихі години для цього отримувача (None — слати цілодобово)."""
    pend = [p for p in st.get("pending", []) if isinstance(p, dict)]
    if key:
        if alt and any(p.get("key") == key for p in pend):
            text = alt
        pend = [p for p in pend if p.get("key") != key]
    pend.append({"to": to, "text": text, "key": key,
                 "until": until.isoformat() if until else None,
                 "quiet": quiet if quiet == "default" else
                 [quiet[0].isoformat("minutes"), quiet[1].isoformat("minutes")]
                 if quiet else None})
    st["pending"] = pend[-100:]


def flush(cfg, st):
    """Надіслати чергу. У тихі години отримувача — тримаємо;
    прострочені нагадування викидаємо."""
    now = now_kyiv()
    pend = [p for p in st.get("pending", []) if isinstance(p, dict)
            and not (p.get("until") and dt.datetime.fromisoformat(p["until"]) < now)]
    left, held, failed = [], 0, False
    for p in pend:
        q = p.get("quiet", "default")
        q = cfg["quiet"] if q == "default" else \
            (dt.time.fromisoformat(q[0]), dt.time.fromisoformat(q[1])) if q else None
        if in_quiet(now, q):
            left.append(p)
            held += 1
        elif failed or not tg_send(cfg["token"], p["to"], p["text"]):
            left.append(p)
            failed = True          # нема зв'язку — решту спробуємо наступного разу
    if held:
        log(f"Тиха година: відкладено повідомлень {held}")
    st["pending"] = left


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


QUEUE_TYPES = {"ГАВ": 1, "СГАВ": 2, "ГПВ": 3}


def queues_by_name(wanted, shared):
    """{'ГПВ': '4.1', 'ГАВ': '3(Р)'} -> такі самі дані, як для адреси."""
    out = {}
    for t, name in wanted.items():
        tid = QUEUE_TYPES[t]
        if tid not in shared.setdefault("types", {}):
            shared["types"][tid] = http(Q_API + f"outage-queue/by-type/{tid}")
        lst = [q for q in shared["types"][tid] if not q.get("deleted")]
        q = next((q for q in lst if norm(q["name"]) == norm(name)), None)
        if not q:
            raise LookupError(f"Черга {t} «{name}» не знайдена. Є: "
                              + ", ".join(x["name"] for x in lst))
        out[t] = {"id": q["id"], "name": q["name"], "on": q.get("enabled") == 1}
    return out


# ---------------------------------------------------------------- графік ГПВ
_slots = {}


def time_slots():
    if not _slots:
        for t in http(Q_API + "schedule/time-series"):
            _slots[t["id"]] = (t["start"][:5], t["end"][:5])
    return _slots


def gpv_blocks(queue_id, active):
    """Відключення черги як суцільні блоки: [[(початок, кінець, 'off'|'maybe'), ...], ...]
    Час — справжні дати (київський час), тож блок може переходити через північ."""
    slots = time_slots()
    segs = []
    for sch in active:
        day = (local(sch["from"]) + dt.timedelta(hours=1)).date()
        for s in sch.get("series", []):
            if s.get("outage_queue_id") != queue_id or s["time_series_id"] not in slots:
                continue
            k = s.get("type")
            cat = ("off" if k in ("OFF", "SURE_OFF") else
                   "maybe" if k == "PROBABLY_OFF" else None)
            if not cat:
                continue
            a, z = slots[s["time_series_id"]]
            sa = dt.datetime.combine(day, dt.time.fromisoformat(a), KYIV)
            sz = dt.datetime.combine(day, dt.time.fromisoformat(z), KYIV)
            if sz <= sa:
                sz += dt.timedelta(days=1)
            segs.append((sa, sz, cat))
    segs.sort()
    blocks = []
    for s in segs:
        if blocks and blocks[-1][-1][1] == s[0]:
            if blocks[-1][-1][2] == s[2]:                     # той самий тип — подовжуємо
                blocks[-1][-1] = (blocks[-1][-1][0], s[1], s[2])
            else:
                blocks[-1].append(s)
        else:
            blocks.append([s])
    return blocks


def day_rows(blocks, day):
    """Відключення одного дня як список [від, до, точно_від, точно_до] ("HH:MM").
    точно_* = None, якщо в блоці лише «можливе» відключення."""
    d0 = dt.datetime.combine(day, dt.time(0), KYIV)
    d1 = d0 + dt.timedelta(days=1)
    t = lambda x: "24:00" if x == d1 else hm(x)
    rows = []
    for b in blocks:
        part = [(max(a, d0), min(z, d1), c) for a, z, c in b if z > d0 and a < d1]
        if not part:
            continue
        sure = [p for p in part if p[2] == "off"]
        rows.append([t(part[0][0]), t(part[-1][1]),
                     t(sure[0][0]) if sure else None, t(sure[-1][1]) if sure else None])
    return rows


def row_text(r, c=False):
    a, z, sa, sz = r
    if not sa:
        return f"🟡 {a}–{z} " + ("можливо" if c else "(можливе відключення)")
    if (sa, sz) == (a, z):
        return f"🔴 {a}–{z}"
    return f"🔴 {a}–{z} (" + ("точно" if c else "точно без світла") + f" {sa}–{sz})"


def _mins(s):
    return int(s[:2]) * 60 + int(s[3:])


def render_day(rows, is_today, now_hm, c=False):
    """Графік дня для повідомлення. Для сьогодні — лише те, що ще не минуло."""
    if is_today:
        rows = [r for r in rows if r[1] > now_hm]
    if not rows:
        if c:
            return "🟢 більше відключень немає" if is_today else "🟢 без відключень"
        return ("🟢 сьогодні більше відключень за графіком немає" if is_today
                else "🟢 відключень не заплановано")
    lines = []
    sure_m = all_m = 0
    cut = _mins(now_hm) if is_today else 0
    for r in rows:
        a, z, sa, sz = r
        line = row_text(r, c)
        if is_today and a <= now_hm:
            line += "  ← зараз"
        lines.append(line)
        all_m += max(0, _mins(z) - max(_mins(a), cut))
        if sa:
            sure_m += max(0, _mins(sz) - max(_mins(sa), cut))
    sh, ah = round(sure_m / 60, 1), round(all_m / 60, 1)
    hours = f"{sh:g}–{ah:g} год" if ah != sh else f"{sh:g} год"
    if c:
        lines.append(f"≈ {hours} без світла" + (" (ще)" if is_today else ""))
    else:
        lines.append(("Ще без світла сьогодні: " if is_today else "Без світла: ") + hours)
    return "\n".join(lines)


def diff_rows(old, new, is_today, now_hm, c=False):
    """Що змінилось у графіку дня. Минулі зміни (для сьогодні) пропускаються."""
    out, used = [], set()
    past = lambda *rs: is_today and all(r[1] <= now_hm for r in rs)
    rt = lambda r: row_text(r, c)[2:]
    same = set()
    for j, n in enumerate(new):                  # спершу — незмінені відключення
        i = next((i for i, o in enumerate(old) if i not in used and o == n), None)
        if i is not None:
            used.add(i)
            same.add(j)
    for j, n in enumerate(new):
        if j in same:
            continue
        pair = next((i for i, o in enumerate(old) if i not in used
                     and o[0] < n[1] and n[0] < o[1]), None)
        if pair is None:
            if not past(n):
                out.append(("➕ " if c else "➕ додано: ") + rt(n))
            continue
        used.add(pair)
        o = old[pair]
        if o != n and not past(o, n):
            out.append(f"🔄 {rt(o)} → {rt(n)}" if c else
                       f"🔄 було {rt(o)}\n     тепер {rt(n)}")
    for i, o in enumerate(old):
        if i not in used and not past(o):
            out.append(("➖ " if c else "➖ скасовано: ") + rt(o))
    return out


def cspan(x):
    """Коротко: «15.12 09:00–17:00» або «15.12 09:00 – 16.12 17:00»."""
    s, f = local(x["start"]), local(x["finish"])
    return (f"{s:%d.%m} {hm(s)}–{hm(f)}" if s.date() == f.date()
            else f"{fmt_dt(s)} – {fmt_dt(f)}")


def outage_events(qname, blocks, outages, c=False):
    """Нагадування «скоро вимкнуть / увімкнуть» по ВСІХ відключеннях разом:
    графік ГПВ + ремонти зводяться в суцільні проміжки без світла, і бот
    попереджає лише про справжній початок і справжній кінець такого проміжку.
    Повертає [(ключ, час_події, крайній_строк, текст)]."""
    iv = []   # (від, до, від_точно, до_точно, назва_початку)
    for b in blocks:
        first, last = b[0], b[-1]
        sure = [s for s in b if s[2] == "off"]
        if not sure:
            iv.append((first[0], last[1], None, None, "maybe"))
            continue
        a_sure = first[1] if first[2] == "maybe" else first[0]
        z_sure = last[0] if last[2] == "maybe" else last[1]
        iv.append((first[0], last[1], a_sure, z_sure, f"за графіком (ГПВ {qname})"))
    for o in outages.values():
        kind = {"PLAN": "планове відключення", "AVARIYA": "аварійне відключення"}.get(
            o["type"], "відключення")
        why = f" ({o['reason']})" if o["reason"] else ""
        s, f = local(o["start"]), local(o["finish"])
        iv.append((s, f, s, f, f"{kind}{why}"))
    iv.sort(key=lambda x: x[0])
    groups = []
    for x in iv:
        if groups and x[0] <= groups[-1]["z"]:
            g = groups[-1]
            g["parts"].append(x)
            if x[1] > g["z"]:
                g["z"], g["z_sure"] = x[1], x[3]
        else:
            groups.append({"a": x[0], "z": x[1], "a_sure": x[2], "z_sure": x[3],
                           "parts": [x]})
    ev = []
    for g in groups:
        reasons = [p[4] for p in g["parts"]]
        if all(r == "maybe" for r in reasons):          # лише «можливе» відключення
            ev.append((f"off|{g['a'].isoformat()}", g["a"], g["a"] + LATE_OK,
                       f"🟡 Можливо без світла {hm(g['a'])}–{hm(g['z'])}" if c else
                       f"🟡 З {hm(g['a'])} до {hm(g['z'])} за графіком можливе "
                       f"відключення світла."))
            continue
        a, z = g["a"], g["z"]
        first_why = g["parts"][0][4]
        a_s = g["a_sure"] if g["a_sure"] and g["a_sure"] != a else None
        z_s = g["z_sure"] if g["z_sure"] and g["z_sure"] != z else None
        back = f"{hm(z_s)}–{hm(z)}" if z_s else hm(z)
        back_day = "" if z.date() == a.date() else f" ({z:%d.%m})"
        why = ("за графіком" if first_why == "maybe" or first_why.startswith("за графіком")
               else f"— {first_why}")
        others = [r for r in dict.fromkeys(reasons[1:]) if r != "maybe" and r != first_why]
        dl = a_s if a_s else a + LATE_OK
        if c:
            when = f"{hm(a)}–{hm(a_s)}" if a_s else f"о {hm(a)}"
            off = f"⚡ Вимкнуть {when}, до ~{back}{back_day}"
            extra = [r for r in [first_why] + others
                     if r != "maybe" and not r.startswith("за графіком")]
            if extra:
                off += "\n" + "; ".join(extra)
        else:
            if a_s:
                off = (f"⚡ У наступні пів години ({hm(a)}–{hm(a_s)}) мають вимкнути "
                       f"світло {why}.")
            else:
                off = f"⚡ О {hm(a)} мають вимкнути світло {why}."
            if others:
                off += "\nДалі також: " + "; ".join(others) + "."
            off += f"\nПовернути мають орієнтовно о {back}{back_day}. Гасіть комп'ютери 🖥"
        ev.append((f"off|{a.isoformat()}", a, dl, off))
        t, dl = (z_s, z) if z_s else (z, z + LATE_OK)
        if c:
            on = f"💡 Увімкнуть {hm(z_s)}–{hm(z)}" if z_s else f"💡 Увімкнуть о {hm(z)}"
            on += " (не точно)"
        else:
            on = (f"💡 У наступні пів години ({hm(z_s)}–{hm(z)}) мають увімкнути світло"
                  if z_s else f"💡 О {hm(z)} мають увімкнути світло")
            on += ", але це не точно. Готуйте павербанки на зарядку 🔋"
        ev.append((f"on|{t.isoformat()}", t, dl, on))
    return ev


# ---------------------------------------------------------------- перевірка адреси
def check_address(a, ast, shared, first, lead):
    """Повертає список (текст, діє_до | None, ключ | None); оновлює ast."""
    msgs = []

    def say(text, until=None, key=None, alt=None):
        msgs.append((text, until, key, alt))

    qonly = a.get("qonly")          # блок «лише черга», без адреси
    if qonly:
        queues = queues_by_name(qonly, shared)
        ids = {"title": ", ".join(f"{t} {v['name']}" for t, v in sorted(queues.items()))}
    else:
        ast["ids"] = resolve(a, ast.get("ids", {}))
        ids = ast["ids"]
        # --- 1. до яких черг належить будинок + чи увімкнено ГАВ/СГАВ
        queues = {}
        for q in http(Q_API + f"addr/dom/{ids['house_id']}/outage-queue"):
            queues[q["outageType"]["name"]] = {"id": q["outage"]["id"],
                                               "name": q["outage"]["name"],
                                               "on": q["outage"].get("enabled") == 1}
    # заголовок «📍 Назва» — можна вимкнути для адреси рядком «заголовок = ні»
    c = a.get("compact")            # «стиль = коротко»
    head = f"📍 {a['name']}: {ids['title']}\n" if a["header"] else ""
    short = (f"📍 {a['name']} · " if c else f"📍 {a['name']}\n") if a["header"] else ""
    now = now_kyiv()
    old_q = ast.get("queues")
    if first or old_q is None:
        if queues:
            say(head + ("Стежу за чергою: " if qonly else "Ваші черги: ") + ", ".join(
                f"{t} {v['name']}" for t, v in sorted(queues.items())))
        else:
            say(head + "⚠️ Адреса відсутня в графіках черг.")
    elif {t: v["name"] for t, v in queues.items()} != \
         {t: v["name"] for t, v in old_q.items()}:
        say(head + "🔄 Змінилась черга: " + ", ".join(
            f"{t} {v['name']}" for t, v in sorted(queues.items())))
    for t, v in queues.items():
        if t == "ГПВ":
            continue
        was = (old_q or {}).get(t, {}).get("on", False)
        if v["on"] and not was:
            say(short + (f"🚨 {t} {v['name']}: вимкнули" if c else
                         f"🚨 Застосовано {t}! Ваша черга {v['name']} — "
                         "зараз під відключенням."), key=f"gav|{a['name']}|{t}")
        elif was and not v["on"]:
            say(short + (f"✅ {t} {v['name']}: скасовано" if c else
                         f"✅ {t} черга {v['name']} — скасовано."),
                key=f"gav|{a['name']}|{t}")
    ast["queues"] = queues

    blocks, qname = [], ""
    # --- 2. погодинний графік ГПВ
    if "ГПВ" in queues:
        q = queues["ГПВ"]
        blocks = gpv_blocks(q["id"], shared["active"])
        days = sorted({(local(s["from"]) + dt.timedelta(hours=1)).date()
                       for s in shared["active"]})
        old_txt = ast.pop("sched", {})           # старий формат (лише текст)
        old_s = ast.get("sched2", {})
        today = now.date()
        now_hm = hm(now)
        new_s = {}
        for d in days:
            if d < today:
                continue
            k = d.isoformat()
            rows = day_rows(blocks, d)
            new_s[k] = rows
            is_today = d == today
            label = ("сьогодні" if is_today else
                     "завтра" if d == today + dt.timedelta(days=1) else "")
            title = (f"📅 {d:%d.%m} {label}" if c else
                     f"📅 Графік ГПВ {q['name']} на {d:%d.%m} {label}").rstrip()
            if k not in old_s:
                if k in old_txt:                  # перехід зі старого формату — тихо
                    continue
                body = render_day(rows, is_today, now_hm, c)
                if is_today and not [r for r in rows if r[1] > now_hm] and rows:
                    continue                      # усе на сьогодні вже минуло
                say(short + f"{title}:\n{body}",
                    until=dt.datetime.combine(d + dt.timedelta(days=1), dt.time(0), KYIV),
                    key=f"sched|{a['name']}|{k}")
                continue
            if old_s[k] == rows:
                continue
            changes = diff_rows(old_s[k], rows, is_today, now_hm, c)
            if not changes:                       # змінилось лише те, що вже минуло
                continue
            full = render_day(rows, is_today, now_hm, c)
            say(short + f"{title} — зміни:\n" + "\n".join(changes)
                + ("\n\nТепер:\n" if c else "\n\nАктуальний графік:\n") + full,
                until=dt.datetime.combine(d + dt.timedelta(days=1), dt.time(0), KYIV),
                key=f"sched|{a['name']}|{k}", alt=short + f"{title}:\n{full}")
        ast["sched2"] = {k: v for k, v in {**old_s, **new_s}.items()
                         if k >= today.isoformat()}
        qname = q["name"]

    # --- 3. ремонти та аварії (energy.mk.ua/vidklyuchennya) — лише для адрес
    if qonly:
        data = []
    else:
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
        if c:
            kind = {"PLAN": "🔧 Ремонт", "AVARIYA": "⚡ Аварія"}.get(o["type"], "🔧 Відключення")
            span = cspan
            reason = f" · {o['reason']}" if o["reason"] else ""
            full = short + f"{kind} {span(o)}{reason}"
        else:
            span = lambda x: f"з {fmt_dt(local(x['start']))} до {fmt_dt(local(x['finish']))}"
            reason = f"\nПричина: {o['reason']}" if o["reason"] else ""
            full = short + f"{kind}\n{span(o)}{reason}"
        if prev is None:
            say(full, until=local(o["finish"]), key=f"rep|{a['name']}|{oid}")
            continue
        ch = []
        if (prev["start"], prev["finish"]) != (o["start"], o["finish"]):
            ch.append(f"🔄 {span(prev)} → {span(o)}" if c else
                      f"🔄 було {span(prev)}\n     тепер {span(o)}")
        if prev.get("reason") != o["reason"] and o["reason"]:
            ch.append(f"Причина тепер: {o['reason']}")
        if prev.get("type") != o["type"]:
            ch.append(f"Тип тепер: {kind}")
        if ch:
            say(short + f"{kind} — зміни:\n" + "\n".join(ch), until=local(o["finish"]),
                key=f"rep|{a['name']}|{oid}", alt=full)
    for oid, o in old_o.items():
        if oid not in cur and utc(o["start"]) > now:
            say(short + (f"✅ Скасовано (знято з сайту): {cspan(o)}" if c else
                         "✅ Знято з сайту (скасовано?): "
                         f"{TYPE_NAMES.get(o['type'], o['type'])} "
                         f"{fmt_dt(local(o['start']))}–{fmt_dt(local(o['finish']))}"),
                key=f"rep|{a['name']}|{oid}")
    ast["outages"] = cur
    if first and not cur and not qonly:
        say(head + ("🔧 Ремонтів не заплановано" if c else
                    "Планових ремонтів і аварій найближчим часом немає."))
    events = outage_events(qname, blocks, cur, c)

    # --- 4. нагадування «скоро вимкнуть / увімкнуть»
    done = ast.setdefault("reminded", {})
    if lead:
        for key, t, deadline, text in events:
            if key in done or not (t - lead <= now < deadline):
                continue
            done[key] = deadline.isoformat()
            if not first:               # при першому запуску — без нагадувань «на ходу»
                say(short + text, until=deadline)
    for k in [k for k, v in done.items()
              if dt.datetime.fromisoformat(v) < now - dt.timedelta(days=2)]:
        del done[k]
    return msgs


# ---------------------------------------------------------------- один прохід
def run_once():
    cfg = read_config()
    st = load_state()
    if not cfg["addrs"]:
        log("Немає жодної заповненої адреси (addresses.ini / ADDRESSES).")
        return cfg["interval"]
    st.setdefault("addr", {})
    errors = []
    try:
        shared = {"active": http(Q_API + "v2/schedule/active")}
    except Exception as e:
        shared = {"active": []}
        errors.append(f"графік черг: {e}")
    for a in cfg["addrs"]:
        ast = st["addr"].setdefault(a["name"], {})
        first = not ast.get("done_first")
        try:
            msgs = check_address(a, ast, shared, first, cfg["lead"])
            ast["done_first"] = True
            if first and msgs:
                what = "чергою" if a.get("qonly") else "адресою"
                msgs[0] = (f"👋 Бот «Світло» стежить за {what}.\n" + msgs[0][0],) \
                          + msgs[0][1:]
            for text, until, key, alt in msgs:
                queue_msg(st, a["to"], text, until, key, alt, a["quiet"])
            log(f"{a['name']}: ок, нових повідомлень {len(msgs)}")
        except LookupError as e:          # помилка в адресі — пишемо одразу
            if ast.get("bad_addr") != str(e):
                queue_msg(st, cfg["chats"], f"❗ Адреса [{a['name']}]: {e}")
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
            queue_msg(st, cfg["chats"],
                      "⚠️ Не вдається прочитати сайт Миколаївобленерго вже "
                      f"{FAIL_ALERT_AFTER} перевірки поспіль.\n"
                      + "\n".join(errors)[:800], key="fail")
    else:
        if st.get("fails", 0) >= FAIL_ALERT_AFTER:
            queue_msg(st, cfg["chats"], "✅ Сайт знову читається, стежу далі.",
                      key="fail")
        st["fails"] = 0

    flush(cfg, st)
    save_state(st)
    return cfg["interval"]


def main():
    global DRY
    args = sys.argv[1:]
    DRY = "--dry" in args
    if "--reset" in args:
        if os.path.exists(STATE):
            os.remove(STATE)
        print("Збережений стан очищено.")
        return
    if "--test" in args:
        cfg = read_config()
        ok = tg_send(cfg["token"], cfg["chats"], "✅ Тест: бот «Світло» на зв'язку.")
        print("Надіслано." if ok and cfg["token"] else
              "Не надіслано — перевірте token/chat_id.")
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
