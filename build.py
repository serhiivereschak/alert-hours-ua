"""
Рахує години тривог з data/alerts.json і збирає сторінку docs/index.html та таблицю docs/daily.csv.

  python build.py

Правила підрахунку:
- тривоги, що перекриваються, склеюються, тому години не подвоюються;
- тривога через північ ділиться між двома добами;
- рівні рахуються частинами: якщо тривога почалась жовтою і стала червоною, кожна частина йде у свій рівень.
"""
import csv, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
DOCS = HERE / "docs"
CFG = json.loads((HERE / "config.json").read_text(encoding="utf8"))
TZ = ZoneInfo(CFG.get("timezone", "Europe/Kyiv"))
SINCE = CFG.get("since", "2025-01-01")


def ts(s):
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def worst(segs):
    lv = [l for _, l in segs]
    return "red" if "red" in lv else "yellow" if "yellow" in lv else None


def load():
    d = json.loads((DATA / "alerts.json").read_text(encoding="utf8"))
    now = datetime.now(timezone.utc)
    alerts = list(d["alerts"])
    checked = ts(d["checked_at"])
    active = False
    # Відкрита тривога вважається активною, лише якщо канал перевіряли нещодавно.
    if d.get("open") and now - checked < timedelta(hours=2):
        alerts.append({**d["open"], "finished_at": now.isoformat()})
        active = True
    lo = datetime.fromisoformat(SINCE).replace(tzinfo=TZ)
    alerts = [a for a in alerts if ts(a["finished_at"]) > lo]
    lost = [[ts(a), ts(b)] for a, b in d.get("lost_end", []) if ts(b) > lo]
    covered = ts(d["covered_from"]) if d.get("covered_from") else None
    return alerts, checked, active, now, lost, covered


def dataset(covered, lo):
    """Історія з офіційного датасету до моменту, з якого збирає канал, і проміжок без даних між ними."""
    p = DATA / "dataset_alerts.json"
    if not p.exists():
        return [], []
    d = json.loads(p.read_text(encoding="utf8"))
    out = []
    for s, f in d["alerts"]:
        s, f = ts(s), ts(f)
        if covered:
            f = min(f, covered)
        if f > s and f > lo:
            out.append((s, f, None))
    until = ts(d["until"])
    gaps = [[until, covered, "nodata"]] if covered and covered - until > timedelta(hours=1) else []
    return out, gaps


def merge(iv):
    iv.sort(key=lambda x: x[0])
    m = []
    for s, f, lv in iv:
        if m and s <= m[-1][1]:
            m[-1][1] = max(m[-1][1], f)
            if lv == "red" or (lv and not m[-1][2]):
                m[-1][2] = lv
        else:
            m.append([s, f, lv])
    return m


def aggregate(m):
    daily, hod, ev = {}, {}, []
    for s, f, lv in m:
        s, f = s.astimezone(TZ), f.astimezone(TZ)
        ev.append([s.strftime("%Y-%m-%dT%H:%M"), round((f - s).total_seconds() / 60), lv])
        t = s
        while t < f:
            nxt = min(f, t.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            h = (nxt - t).total_seconds() / 3600
            k = t.strftime("%Y-%m-%d")
            daily.setdefault(k, [0, 0])[0] += h
            hod.setdefault(k[:4], [0] * 24)[t.hour] += h
            t = nxt
        daily.setdefault(s.strftime("%Y-%m-%d"), [0, 0])[1] += 1
    return ({k: [round(v[0], 2), v[1]] for k, v in sorted(daily.items())},
            {y: [round(x, 1) for x in v] for y, v in hod.items()}, ev)


def level_stats(alerts):
    """Години по рівнях з першої повної доби, коли канал почав писати рівень."""
    segs, first = [], None
    for a in alerts:
        sg = a.get("segments") or [[a["started_at"], None]]
        end = ts(a["finished_at"])
        for i, (t0, lv) in enumerate(sg):
            s = ts(t0)
            f = ts(sg[i + 1][0]) if i + 1 < len(sg) else end
            if lv and (first is None or s < first):
                first = s
            segs.append((s, f, lv))
    if first is None:
        return None
    fl = first.astimezone(TZ)
    lo = fl.replace(hour=0, minute=0, second=0, microsecond=0)
    if fl.hour >= 6:
        lo += timedelta(days=1)
    idx = {"yellow": 0, "red": 1, None: 2}
    daily = {}
    for s, f, lv in segs:
        s, f = max(s, lo).astimezone(TZ), f.astimezone(TZ)
        while s < f:
            nxt = min(f, (s + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
            daily.setdefault(s.strftime("%Y-%m-%d"), [0, 0, 0, 0, 0])[idx[lv]] += (nxt - s).total_seconds() / 3600
            s = nxt
    for a in alerts:
        s, w = ts(a["started_at"]), worst(a.get("segments") or [])
        if s >= lo and w:
            daily.setdefault(s.astimezone(TZ).strftime("%Y-%m-%d"), [0, 0, 0, 0, 0])[3 + idx[w]] += 1
    return {"from": lo.strftime("%Y-%m-%d"),
            "daily": {k: [round(v[0], 2), round(v[1], 2), round(v[2], 2), v[3], v[4]] for k, v in sorted(daily.items())}}


def main():
    alerts, checked, active, now, lost, covered = load()
    iv = [(ts(a["started_at"]), ts(a["finished_at"]), worst(a.get("segments") or [])) for a in alerts]
    ds, ds_gaps = dataset(covered, datetime.fromisoformat(SINCE).replace(tzinfo=TZ))
    iv += ds
    m = merge([x for x in iv if x[1] > x[0]])
    daily, hod, ev = aggregate(m)
    levels = level_stats(alerts)
    D = {
        "daily": daily, "hod": hod, "events": ev,
        "last": checked.astimezone(TZ).strftime("%Y-%m-%dT%H:%M"),
        "updated": now.astimezone(TZ).strftime("%Y-%m-%dT%H:%M"),
        "stale": (now - checked) > timedelta(hours=3),
        "active": active, "gaps": [[a.astimezone(TZ).strftime("%Y-%m-%dT%H:%M"), b.astimezone(TZ).strftime("%Y-%m-%dT%H:%M"), why]
                 for a, b, why in sorted(ds_gaps + [[a, b, "lost_end"] for a, b in lost])], "levels": levels,
        "cfg": {k: CFG.get(k) for k in ("title", "region", "channel", "channel_title", "since", "repo_url")},
    }
    DOCS.mkdir(exist_ok=True)
    tpl = (HERE / "template.html").read_text(encoding="utf8")
    page = tpl.replace("/*DATA*/", "const DATA=" + json.dumps(D, ensure_ascii=False, separators=(",", ":")) + ";")
    (DOCS / "index.html").write_text(page, encoding="utf8")
    lv = (levels or {}).get("daily", {})
    with open(DOCS / "daily.csv", "w", newline="", encoding="utf8") as f:
        w = csv.writer(f)
        w.writerow(["date", "hours", "alerts", "yellow_hours", "red_hours"])
        for k, (h, n) in daily.items():
            y = lv.get(k, [None, None])
            w.writerow([k, h, n, y[0] if y[0] is not None else "", y[1] if y[1] is not None else ""])
    print(f"built: {len(ev)} alerts, {len(daily)} days, last check {D['last']}, active={active}")


if __name__ == "__main__":
    main()
