"""
Збирає історію тривог з публічного Telegram-каналу через веб-стрічку t.me/s/<канал>.

Канал має писати лише про вашу територію: кожне «тривога» відкриває тривогу, «відбій» закриває.
Рівні (жовтий / червоний) беруться зі слів «жовтий рівень» і «червоний рівень» у тексті.

  python collect.py --since 2025-01-01   # перший запуск: дозбір історії
  python collect.py                      # далі: лише нові повідомлення
  python collect.py --check              # показати, як розпізнано останні повідомлення

Результат: data/messages.jsonl (сирі пости) і data/alerts.json (інтервали тривог).
"""
import argparse, html, json, re, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
CFG = json.loads((HERE / "config.json").read_text(encoding="utf8"))
CH = CFG["channel"]
LOST_END_HOURS = CFG.get("lost_end_hours", 3)
UA = {"User-Agent": "Mozilla/5.0 (compatible; alert-hours-ua)"}


def page(before=None):
    u = f"https://t.me/s/{CH}" + (f"?before={before}" if before else "")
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


def classify(text):
    t = text.lower()
    # Повідомлення лише про окрему громаду (не район чи область) не рахуємо.
    if CFG.get("skip_hromada_only") and ("громад" in t or " тг" in t) and "район" not in t and "область" not in t:
        return None, None
    if any(w in t for w in CFG.get("end_words", ["відбій"])):
        return "end", None
    if any(w in t for w in CFG.get("start_words", ["тривог"])):
        lv = "red" if "червоний рівень" in t else "yellow" if "жовтий рівень" in t else None
        return "start", lv
    return None, None


def parse(msgs):
    out, cur = [], None
    lost = []  # проміжки, де канал пропустив відбій
    for m in msgs:
        k, lv = classify(m["text"])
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


def load(mp):
    known = {}
    if mp.exists():
        for line in mp.read_text(encoding="utf8").splitlines():
            if line.strip():
                m = json.loads(line)
                known[m["id"]] = m
    return known


def check():
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p, _ = page()
    for m in p[-15:]:
        k, lv = classify(m["text"])
        print(f"{m['ts'][:16]}  {(k or '-'):5} {(lv or ''):6} {m['text'][:90]!r}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD, до якої дати дозбирати історію")
    ap.add_argument("--delay", type=float, default=1.5, help="пауза між сторінками, с")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.check:
        return check()
    DATA.mkdir(exist_ok=True)
    mp = DATA / "messages.jsonl"
    known = load(mp)
    since = a.since or (None if known else CFG.get("since"))
    max_known = max(known) if known else 0
    before, pages, new, fails = None, 0, 0, 0
    while pages < 2000:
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
            if m["id"] not in known:
                known[m["id"]] = m
                new += 1
        oldest = min((m["ts"] for m in p), default="9999")
        if since and oldest[:10] < since:
            break
        if not since and min_id <= max_known:
            break
        if min_id <= 1:
            break
        before = min_id
        time.sleep(a.delay)
    msgs = sorted(known.values(), key=lambda m: m["id"])
    tmp = mp.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(m, ensure_ascii=False) + "\n" for m in msgs), encoding="utf8")
    tmp.replace(mp)
    alerts, cur, lost = parse(msgs)
    res = {"alerts": alerts, "open": cur, "lost_end": lost,
           "covered_from": msgs[0]["ts"] if msgs else None,
           "last_msg": msgs[-1]["ts"] if msgs else None,
           "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")}
    op = DATA / "alerts.json"
    tmp = op.with_suffix(".tmp")
    tmp.write_text(json.dumps(res, ensure_ascii=False, indent=0), encoding="utf8")
    tmp.replace(op)
    print(f"pages={pages} new={new} msgs={len(msgs)} alerts={len(alerts)} open={'yes' if cur else 'no'}", flush=True)


if __name__ == "__main__":
    main()
