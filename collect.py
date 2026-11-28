"""
Збирає тривоги з публічного Telegram-каналу через веб-стрічку t.me/s/<канал>.

Два режими (поле "mode" у config.json):

  local     канал пише лише про вашу територію (канал громади чи району).
            Кожне «тривога» відкриває тривогу, «відбій» закриває.
  national  загальнонаціональний канал (за замовчуванням @UkraineAlarmSignal), де в одному
            повідомленні бувають десятки районів. Беруться лише рядки з назвами зі списку "match".
            Нові повідомлення шукаються пошуком каналу за словом "search" (1 запит за прогін).

Історію до старту збору можна взяти з відкритого офіційного датасету (поле "dataset"):
github.com/Vadimkin/ukrainian-air-raid-sirens-dataset. Він оновлювався до 07.09.2026.

  python collect.py                      # звичайний прогін (так працює GitHub Actions)
  python collect.py --since 2025-01-01   # дозбір історії з каналу (national: гортає весь канал, це довго)
  python collect.py --dataset            # дозавантажити історію з датасету
  python collect.py --check              # показати, як розпізнано останні повідомлення

Результат: data/messages.jsonl, data/alerts.json, data/dataset_alerts.json (якщо є датасет).
"""
import argparse, csv, html, io, json, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
CFG = json.loads((HERE / "config.json").read_text(encoding="utf8"))
MODE = CFG.get("mode", "local")
CH = CFG.get("channel") or ("UkraineAlarmSignal" if MODE == "national" else None)
MATCH = {m.strip() for m in CFG.get("match", [])}
LOST_END_HOURS = CFG.get("lost_end_hours", 3)
UA = {"User-Agent": "Mozilla/5.0 (compatible; alert-hours-ua)"}
DATASET_URL = "https://raw.githubusercontent.com/Vadimkin/ukrainian-air-raid-sirens-dataset/main/datasets/official_data_uk.csv"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


def page(before=None, q=None):
    params = {}
    if q:
        params["q"] = q
    if before:
        params["before"] = before
    u = f"https://t.me/s/{CH}" + ("?" + urllib.parse.urlencode(params) if params else "")
    s = urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=30).read().decode()
    out, ids = [], []
    for blk in re.split(r'(?=<div class="tgme_widget_message_wrap)', s)[1:]:
        pid = re.search(rf'data-post="{re.escape(CH)}/(\d+)"', blk, re.I)
        if pid:
            ids.append(int(pid.group(1)))
        dt = re.search(r'datetime="([^"]+)"', blk)
        tx = re.search(r"tgme_widget_message_text[^>]*>(.*?)</div>", blk, re.S)
        if pid and dt and tx:
            text = html.unescape(re.sub(r"<[^>]+>", " ", re.sub(r"<br\s*/?>", "\n", tx.group(1))))
            out.append({"id": int(pid.group(1)), "ts": dt.group(1), "text": re.sub(r"[ \t]+", " ", text).strip()})
    return out, (min(ids) if ids else None)


# ── Розпізнавання ────────────────────────────────────────────────────────────
def classify_local(text):
    t = text.lower()
    # Повідомлення лише про окрему громаду (не район чи область) не рахуємо.
    if CFG.get("skip_hromada_only") and ("громад" in t or " тг" in t) and "район" not in t and "область" not in t:
        return []
    if any(w in t for w in CFG.get("end_words", ["відбій"])):
        return [("end", None)]
    if any(w in t for w in CFG.get("start_words", ["тривог"])):
        return [("start", "red" if "червоний рівень" in t else "yellow" if "жовтий рівень" in t else None)]
    return []


def action_of(line):
    l = line.lower()
    if "відбій червоної" in l:
        return ("start", "yellow")  # червоний знизили до жовтого, тривога триває
    if "відбій" in l:
        return ("end", None)
    if "червоний рівень" in l:
        return ("start", "red")
    if "жовтий рівень" in l:
        return ("start", "yellow")
    if "загроз" in l:
        return ("skip", None)  # попередження про БПЛА, КАБи тощо, не тривога
    if "повітряна тривога" in l:
        return ("start", None)
    return None


def place_of(line):
    return re.sub(r"^[^0-9A-Za-zА-Яа-яЇїІіЄєҐґ']+", "", line).strip()


def classify_national(text):
    lines = [x.strip() for x in text.split("\n") if x.strip()]
    res, act = [], None
    for i, line in enumerate(lines):
        if line.startswith("•"):
            if act and act[0] != "skip" and place_of(line) in MATCH:
                res.append(act)
            continue
        a = action_of(line)
        if a:
            act = a
            continue
        # Формат «🟡 Бердичівський район (Житомирська обл.)» + наступний рядок з дією
        nxt = action_of(lines[i + 1]) if i + 1 < len(lines) else None
        if nxt and nxt[0] != "skip" and place_of(line) in MATCH:
            res.append(nxt)
    return res


def events(text):
    return classify_national(text) if MODE == "national" else classify_local(text)


def parse(msgs):
    out, cur = [], None
    lost = []  # проміжки, де канал пропустив відбій
    for m in msgs:
        for k, lv in events(m["text"]):
            if k == "end" and cur:
                cur["finished_at"] = m["ts"]
                cur.pop("_last", None)
                out.append(cur)
                cur = None
            elif k == "start":
                if cur is not None and (lv is None or lv == cur["segments"][-1][1]):
                    # Повтор «тривоги» через кілька годин без відбою: відбій загубився.
                    # Стару тривогу закриваємо на останньому відомому повідомленні, проміжок позначаємо.
                    gap = datetime.fromisoformat(m["ts"]) - datetime.fromisoformat(cur["_last"])
                    if gap.total_seconds() >= LOST_END_HOURS * 3600:
                        cur["finished_at"] = cur.pop("_last")
                        out.append(cur)
                        lost.append([cur["finished_at"], m["ts"]])
                        cur = None
                if cur is None:
                    cur = {"started_at": m["ts"], "segments": [[m["ts"], lv]]}
                elif lv and cur["segments"][-1][1] != lv:
                    cur["segments"].append([m["ts"], lv])
                cur["_last"] = m["ts"]
    if cur:
        cur = {k: v for k, v in cur.items() if k != "_last"}
    return out, cur, lost


# ── Збір ─────────────────────────────────────────────────────────────────────
def load(mp):
    known = {}
    if mp.exists():
        for line in mp.read_text(encoding="utf8").splitlines():
            if line.strip():
                m = json.loads(line)
                known[m["id"]] = m
    return known


def fetch_local(known, since, delay, keep=None, max_pages=2000):
    max_known = max(known) if known else 0
    before, pages, new, fails = None, 0, 0, 0
    while pages < max_pages:
        try:
            p, min_id = page(before)
        except Exception as e:
            fails += 1
            print("page failed", before, repr(e), flush=True)
            if fails >= 5:
                raise
            time.sleep(30)
            continue
        pages += 1
        if min_id is None:
            break
        for m in p:
            if m["id"] not in known and (keep is None or keep(m)):
                known[m["id"]] = m
                new += 1
        oldest = min((m["ts"] for m in p), default="9999")
        if pages % 100 == 0:
            print(f"  {pages} сторінок, дійшли до {oldest[:16]}", flush=True)
        if since and oldest[:10] < since:
            break
        if not since and min_id <= max_known:
            break
        if min_id <= 1:
            break
        before = min_id
        time.sleep(delay)
    return pages, new


def fetch_national(known):
    # Пошук каналу віддає ~20 останніх збігів. При запуску кожні 30 хв цього з запасом досить.
    q = CFG.get("search") or next(iter(MATCH)).split(" (")[0]
    p, _ = page(q=q)
    new = 0
    for m in p:
        if m["id"] not in known and events(m["text"]):
            known[m["id"]] = m
            new += 1
    return 1, new


def dataset_backfill():
    ds = CFG.get("dataset")
    if not ds:
        print("config.json: немає поля dataset", flush=True)
        return
    print("завантажую датасет (~40 МБ)...", flush=True)
    raw = urllib.request.urlopen(urllib.request.Request(DATASET_URL, headers=UA), timeout=300).read().decode("utf8")
    since = CFG.get("since", "2025-01-01")
    out, last = [], ""
    for r in csv.DictReader(io.StringIO(raw)):
        if r["finished_at"] > last:
            last = r["finished_at"]
        if r["oblast"] != ds["oblast"] or r["started_at"][:10] < since or not r["finished_at"]:
            continue
        if r["level"] == "oblast" or r["raion"] == ds.get("raion"):
            out.append([r["started_at"].replace(" ", "T"), r["finished_at"].replace(" ", "T")])
    res = {"alerts": out, "until": last.replace(" ", "T"), "source": DATASET_URL, "loaded_at": now_iso()}
    (DATA / "dataset_alerts.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf8")
    print(f"датасет: {len(out)} тривог, дані до {res['until']}", flush=True)


def covered_from(prev, msgs, since):
    old = prev.get("covered_from")
    if since:
        s = since + "T00:00:00+00:00"
        return min(old, s) if old else s
    if old:
        return old
    if MODE == "national":
        return now_iso() if not msgs else msgs[0]["ts"]
    return msgs[0]["ts"] if msgs else now_iso()


def check():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if MODE == "national":
        q = CFG.get("search") or next(iter(MATCH)).split(" (")[0]
        p, _ = page(q=q)
    else:
        p, _ = page()
    for m in p[-15:]:
        ev = events(m["text"]) or [("-", None)]
        print(m["ts"][:16], " ".join(f"{k}{'/' + lv if lv else ''}" for k, lv in ev), "|", m["text"][:100].replace("\n", " / "))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="local: YYYY-MM-DD, до якої дати дозбирати історію з каналу")
    ap.add_argument("--delay", type=float, default=1.5, help="пауза між сторінками, с")
    ap.add_argument("--dataset", action="store_true", help="дозавантажити історію з офіційного датасету")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if a.check:
        return check()
    DATA.mkdir(exist_ok=True)
    if a.dataset or (CFG.get("dataset") and not (DATA / "dataset_alerts.json").exists()):
        dataset_backfill()
    mp = DATA / "messages.jsonl"
    known = load(mp)
    if MODE == "national" and a.since:
        # Разовий дозбір: гортаємо весь канал назад і лишаємо лише повідомлення про нашу територію.
        pages, new = fetch_local(known, a.since, a.delay, keep=lambda m: bool(events(m["text"])), max_pages=100000)
        pages2, new2 = fetch_national(known)
        pages, new = pages + pages2, new + new2
    elif MODE == "national":
        pages, new = fetch_national(known)
    else:
        pages, new = fetch_local(known, a.since or (None if known else CFG.get("since")), a.delay)
    msgs = sorted(known.values(), key=lambda m: m["id"])
    tmp = mp.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in msgs), encoding="utf8")
    tmp.replace(mp)
    alerts, cur, lost = parse(msgs)
    op = DATA / "alerts.json"
    prev = json.loads(op.read_text(encoding="utf8")) if op.exists() else {}
    res = {"alerts": alerts, "open": cur, "lost_end": lost,
           # Звідки канал покриває все: для national це перший прогін або дата дозбору.
           "covered_from": covered_from(prev, msgs, a.since),
           "last_msg": msgs[-1]["ts"] if msgs else None,
           "checked_at": now_iso()}
    tmp = op.with_suffix(".tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False, indent=0), encoding="utf8")
    tmp.replace(op)
    print(f"mode={MODE} pages={pages} new={new} msgs={len(msgs)} alerts={len(alerts)} open={'yes' if cur else 'no'}", flush=True)


if __name__ == "__main__":
    main()
