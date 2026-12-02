#!/usr/bin/env python3
"""民泊カレンダー生成スクリプト。

AirbnbとBooking.comのiCalを取得して統合し、清掃シフト(shifts.csv)と組み合わせて、
Webページと、Googleカレンダー登録用の.icsを出力します。

使い方:
    python scripts/build.py --out site            # 本番(環境変数 ICAL_FEEDS を使う)
    python scripts/build.py --out site --demo     # デモデータで試す
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
SOURCES = {"airbnb": "Airbnb", "booking": "Booking.com"}


# ---------------------------------------------------------------------------
# iCal の解析
# ---------------------------------------------------------------------------
@dataclass
class Event:
    start: date
    end: date  # 終了日(含まない)。宿泊では「チェックアウト日」
    summary: str
    source: str
    kind: str  # "reservation" | "block"


def unfold(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and lines:
            lines[-1] += raw[1:]
        else:
            lines.append(raw)
    return lines


def unescape(value: str) -> str:
    return (
        value.replace("\\n", " ").replace("\\N", " ")
        .replace("\\,", ",").replace("\\;", ";").replace("\\\\", "\\")
    )


def parse_ics_date(value: str) -> date | None:
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})(Z)?)?$", value.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, z = m.groups()
    day = date(int(y), int(mo), int(d))
    if hh is not None and z:  # UTC → 日本時間の日付
        dt = datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss), tzinfo=timezone.utc)
        return dt.astimezone(JST).date()
    return day


def classify(source: str, summary: str) -> str:
    """Airbnbの「Not available」は予約ではなくブロック。
    Booking.comは予約とブロックを区別できないため、すべて予約として扱う。"""
    s = summary.lower()
    if source == "airbnb" and ("not available" in s or "利用不可" in s):
        return "block"
    return "reservation"


def parse_ics(text: str, source: str) -> list[Event]:
    events: list[Event] = []
    cur: dict[str, str] | None = None
    for line in unfold(text):
        if line.strip() == "BEGIN:VEVENT":
            cur = {}
        elif line.strip() == "END:VEVENT":
            if cur and "DTSTART" in cur:
                start = parse_ics_date(cur["DTSTART"])
                end = parse_ics_date(cur["DTEND"]) if "DTEND" in cur else None
                status = cur.get("STATUS", "").upper()
                if start and status != "CANCELLED":
                    if end is None or end <= start:
                        end = start + timedelta(days=1)
                    summary = unescape(cur.get("SUMMARY", ""))
                    events.append(Event(start, end, summary, source, classify(source, summary)))
            cur = None
        elif cur is not None and ":" in line:
            head, _, value = line.partition(":")
            cur[head.split(";")[0].upper()] = value
    return events


# ---------------------------------------------------------------------------
# 統合(重複の整理)と清掃日の判定
# ---------------------------------------------------------------------------
@dataclass
class Span:
    start: date
    end: date
    sources: set[str] = field(default_factory=set)


def merge_overlapping(spans: list[Span]) -> list[Span]:
    """重なっている期間だけを1つにまとめる。連泊の間に挟まる「チェックアウト日=次のチェックイン日」は
    重なりとみなさず、別々の予約として残す。"""
    out: list[Span] = []
    for s in sorted(spans, key=lambda x: (x.start, x.end)):
        if out and s.start < out[-1].end:
            out[-1].end = max(out[-1].end, s.end)
            out[-1].sources |= s.sources
        else:
            out.append(Span(s.start, s.end, set(s.sources)))
    return out


def subtract(blocks: list[Span], reservations: list[Span]) -> list[Span]:
    """予約で埋まっている部分をブロックから除く(他サイトからの連携で重複表示になるのを防ぐ)。"""
    result: list[Span] = []
    for b in blocks:
        pieces = [(b.start, b.end)]
        for r in reservations:
            nxt = []
            for s, e in pieces:
                if r.end <= s or r.start >= e:
                    nxt.append((s, e))
                    continue
                if s < r.start:
                    nxt.append((s, r.start))
                if r.end < e:
                    nxt.append((r.end, e))
            pieces = nxt
        result += [Span(s, e, set(b.sources)) for s, e in pieces if s < e]
    return result


@dataclass
class Shift:
    day: date
    prop: str
    staff: str
    start: str
    end: str
    note: str


@dataclass
class Cleaning:
    prop: str
    day: date
    same_day: bool
    next_checkin: date | None
    shifts: list[Shift] = field(default_factory=list)
    extra: bool = False  # 予約のチェックアウトに紐づかない手動の清掃


def compute_cleanings(prop_id: str, reservations: list[Span]) -> list[Cleaning]:
    result = []
    for r in reservations:
        same_day = any(o.start == r.end for o in reservations if o is not r)
        later = [o.start for o in reservations if o.start >= r.end and o is not r]
        result.append(Cleaning(prop_id, r.end, same_day, min(later) if later else None))
    return result


def parse_day(text: str) -> date | None:
    m = re.match(r"^\s*(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s*$", text or "")
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def load_shifts(path: Path, props: list[dict], warnings: list[str]) -> list[Shift]:
    if not path.exists():
        return []
    by_key = {}
    for p in props:
        by_key[p["id"].lower()] = p["id"]
        by_key[p["name"].lower()] = p["id"]
    shifts: list[Shift] = []
    with path.open(encoding="utf-8-sig", newline="") as f:
        lines = [ln for ln in f if ln.strip() and not ln.lstrip().startswith("#")]
    reader = csv.DictReader(lines)
    for i, row in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        day = parse_day(row.get("date", ""))
        pid = by_key.get(row.get("property", "").lower())
        if not day:
            warnings.append(f"shifts.csv {i}行目: 日付「{row.get('date', '')}」を読み取れません(例: 2026-12-05)")
            continue
        if not pid:
            warnings.append(f"shifts.csv {i}行目: 物件「{row.get('property', '')}」が config.yml にありません")
            continue
        if not row.get("staff"):
            warnings.append(f"shifts.csv {i}行目: 担当者が空欄です")
            continue
        shifts.append(Shift(day, pid, row["staff"], row.get("start", ""), row.get("end", ""), row.get("note", "")))
    return shifts


def attach_shifts(cleanings: list[Cleaning], shifts: list[Shift], reservations: dict[str, list[Span]]) -> list[Cleaning]:
    index = {(c.prop, c.day): c for c in cleanings}
    for s in shifts:
        c = index.get((s.prop, s.day))
        if c is None:  # 予約と関係のない清掃(大掃除など)
            later = [r.start for r in reservations.get(s.prop, []) if r.start >= s.day]
            c = Cleaning(s.prop, s.day, False, min(later) if later else None, extra=True)
            index[(s.prop, s.day)] = c
            cleanings.append(c)
        c.shifts.append(s)
    return sorted(cleanings, key=lambda c: (c.day, c.prop))


# ---------------------------------------------------------------------------
# 取得(失敗時は前回成功したデータを使う)
# ---------------------------------------------------------------------------
def parse_feed_list(text: str) -> list[tuple[str, str, str]]:
    """ICAL_FEEDS: 1行1件で「物件ID,airbnb|booking,URL」。"""
    feeds = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",", 2)]
        if len(parts) == 3 and parts[1].lower() in SOURCES and parts[2].startswith(("http://", "https://", "webcal://")):
            feeds.append((parts[0], parts[1].lower(), parts[2].replace("webcal://", "https://", 1)))
    return feeds


def fetch(url: str, timeout: int = 20, retries: int = 2) -> str:
    last: Exception | None = None
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "minpaku-calendar/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as res:
                body = res.read().decode("utf-8", errors="replace")
            if "BEGIN:VCALENDAR" not in body:
                raise ValueError("iCalではない応答でした")
            return body
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as e:
            last = e
    raise RuntimeError(str(last))


def collect(feeds, state_dir: Path, now: datetime, fetcher=fetch):
    """戻り値: (events_by_property, feed_status_list)。失敗しても前回成功分で続行する。"""
    cache = state_dir / "last_good"
    cache.mkdir(parents=True, exist_ok=True)
    events: dict[str, list[Event]] = {}
    status = []
    for pid, source, url in feeds:
        path = cache / f"{pid}__{source}.ics"
        meta_path = cache / f"{pid}__{source}.json"
        entry = {"p": pid, "src": source, "status": "ok", "events": 0, "last_ok": now.isoformat(), "error": ""}
        try:
            text = fetcher(url)
            path.write_text(text, encoding="utf-8")
            meta_path.write_text(json.dumps({"last_ok": now.isoformat()}), encoding="utf-8")
        except Exception as e:  # noqa: BLE001 - どんな失敗でも前回データで続行する
            entry["error"] = type(e).__name__  # URLは秘密なのでメッセージは残さない
            if path.exists():
                text = path.read_text(encoding="utf-8")
                entry["status"] = "stale"
                try:
                    entry["last_ok"] = json.loads(meta_path.read_text(encoding="utf-8"))["last_ok"]
                except Exception:  # noqa: BLE001
                    entry["last_ok"] = ""
            else:
                entry["status"] = "failed"
                entry["last_ok"] = ""
                status.append(entry)
                continue
        evs = parse_ics(text, source)
        entry["events"] = len(evs)
        events.setdefault(pid, []).extend(evs)
        status.append(entry)
    return events, status


# ---------------------------------------------------------------------------
# デモデータ
# ---------------------------------------------------------------------------
def demo_events(props: list[dict], today: date):
    """見た目の確認用。実在の予約ではありません。"""
    events: dict[str, list[Event]] = {}
    for i, p in enumerate(props):
        evs: list[Event] = []
        d = today - timedelta(days=4 + (i % 3))
        k = 0
        while d < today + timedelta(days=50):
            nights = 1 + ((i * 3 + k * 2) % 4)
            src = "airbnb" if (i + k) % 2 == 0 else "booking"
            evs.append(Event(d, d + timedelta(days=nights), "Reserved" if src == "airbnb" else "CLOSED - Not available", src, "reservation"))
            gap = (0, 1, 2, 0, 3)[(i + k) % 5]  # 0 のものは連泊(当日入れ替え)
            d = d + timedelta(days=nights + gap)
            k += 1
        if i % 3 == 0:
            b = today + timedelta(days=20 + i)
            evs.append(Event(b, b + timedelta(days=2), "Airbnb (Not available)", "airbnb", "block"))
        events[p["id"]] = evs
    status = [{"p": p["id"], "src": s, "status": "ok", "events": len(events[p["id"]]), "last_ok": "", "error": ""}
              for p in props for s in SOURCES]
    return events, status


def demo_shifts(cleanings: list[Cleaning], today: date) -> list[Shift]:
    staff = ["田中", "佐藤", "鈴木"]
    shifts = []
    k = 0
    for n, c in enumerate(sorted(cleanings, key=lambda c: (c.day, c.prop))):
        if c.day < today - timedelta(days=1) or c.day > today + timedelta(days=21):
            continue
        if n % 3 == 2:  # 一部は未割当のまま
            continue
        timed = k % 2 == 0
        shifts.append(Shift(c.day, c.prop, staff[k % 3], "10:30" if timed else "", "13:30" if timed else "",
                            "布団カバー交換" if k % 4 == 0 else ""))
        k += 1
    return shifts


# ---------------------------------------------------------------------------
# ICS 出力
# ---------------------------------------------------------------------------
def fold(line: str) -> str:
    """RFC5545: 75バイトで折り返す(UTF-8の文字は途中で切らない)。"""
    out, cur, size = [], "", 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if size + b > 74:
            out.append(cur)
            cur, size = " " + ch, 1 + b
        else:
            cur += ch
            size += b
    out.append(cur)
    return "\r\n".join(out)


def esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def ics_stamp(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def jst_to_utc(day: date, hhmm: str) -> str:
    h, m = hhmm.split(":")
    dt = datetime(day.year, day.month, day.day, int(h), int(m), tzinfo=JST)
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def valid_time(text: str) -> bool:
    return bool(re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", text or ""))


def make_ics(name: str, items: list[dict], now: datetime) -> str:
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//minpaku-calendar//JA", "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH", f"X-WR-CALNAME:{esc(name)}", "X-WR-TIMEZONE:Asia/Tokyo",
        "REFRESH-INTERVAL;VALUE=DURATION:PT15M", "X-PUBLISHED-TTL:PT15M",
    ]
    for it in items:
        uid = hashlib.sha1(it["uid"].encode("utf-8")).hexdigest() + "@minpaku-calendar"
        lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{ics_stamp(now)}"]
        if it.get("start_time") and it.get("end_time"):
            lines += [f"DTSTART:{jst_to_utc(it['start'], it['start_time'])}", f"DTEND:{jst_to_utc(it['start'], it['end_time'])}"]
        else:
            lines += [f"DTSTART;VALUE=DATE:{it['start']:%Y%m%d}", f"DTEND;VALUE=DATE:{it['end']:%Y%m%d}"]
        lines.append(f"SUMMARY:{esc(it['summary'])}")
        if it.get("description"):
            lines.append(f"DESCRIPTION:{esc(it['description'])}")
        lines += ["TRANSP:TRANSPARENT", "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(fold(ln) for ln in lines) + "\r\n"


def fmt_md(d: date | None) -> str:
    return f"{d.month}/{d.day}" if d else "なし"


def cleaning_item(c: Cleaning, pname: str, shift: Shift | None = None) -> dict:
    who = shift.staff if shift else ("・".join(s.staff for s in c.shifts) if c.shifts else "")
    title = f"清掃 {pname}" + (f"({who})" if who else "(未割当)")
    notes = []
    if c.same_day:
        notes.append("当日チェックインあり")
    notes.append(f"次の予約: {fmt_md(c.next_checkin)}" if c.next_checkin else "次の予約: なし")
    use = shift or (c.shifts[0] if len(c.shifts) == 1 else None)
    if use and use.note:
        notes.append(use.note)
    item = {"uid": f"clean|{c.prop}|{c.day}|{shift.staff if shift else 'all'}", "summary": title,
            "description": "\n".join(notes), "start": c.day, "end": c.day + timedelta(days=1)}
    if use and valid_time(use.start) and valid_time(use.end):
        item["start_time"], item["end_time"] = use.start, use.end
    return item


# ---------------------------------------------------------------------------
# 組み立て
# ---------------------------------------------------------------------------
def slug(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def build(args) -> int:
    now = datetime.now(JST) if not args.now else datetime.fromisoformat(args.now).astimezone(JST)
    today = now.date()
    cfg = yaml.safe_load((ROOT / "config.yml").read_text(encoding="utf-8"))
    props = cfg["properties"]
    pname = {p["id"]: p["name"] for p in props}
    warnings: list[str] = []

    if args.demo:
        events, feed_status = demo_events(props, today)
    else:
        feeds = parse_feed_list(os.environ.get("ICAL_FEEDS", ""))
        if not feeds:
            print("ICAL_FEEDS が空です。README の手順で Secrets に登録してください。", file=sys.stderr)
            return 1
        known = {p["id"] for p in props}
        for pid, _, _ in feeds:
            if pid not in known:
                warnings.append(f"ICAL_FEEDS の物件ID「{pid}」が config.yml にありません")
        feeds = [f for f in feeds if f[0] in known]
        events, feed_status = collect(feeds, ROOT / ".state", now)

    # 物件ごとに統合
    reservations: dict[str, list[Span]] = {}
    blocks: dict[str, list[Span]] = {}
    for p in props:
        evs = events.get(p["id"], [])
        res = merge_overlapping([Span(e.start, e.end, {e.source}) for e in evs if e.kind == "reservation"])
        blk = merge_overlapping([Span(e.start, e.end, {e.source}) for e in evs if e.kind == "block"])
        reservations[p["id"]] = res
        blocks[p["id"]] = subtract(blk, res)

    cleanings: list[Cleaning] = []
    for p in props:
        cleanings += compute_cleanings(p["id"], reservations[p["id"]])

    if args.demo:
        shifts = demo_shifts(cleanings, today)
    else:
        shifts = load_shifts(ROOT / "shifts.csv", props, warnings)
    cleanings = attach_shifts(cleanings, shifts, reservations)

    lo, hi = today - timedelta(days=60), today + timedelta(days=365)
    cleanings = [c for c in cleanings if lo <= c.day <= hi]

    # トークン(URLの一部)。推測されにくい文字列を Secrets に入れてください。
    owner_tok = os.environ.get("OWNER_TOKEN", "").strip()
    staff_tok = os.environ.get("STAFF_TOKEN", "").strip()
    if not owner_tok or not staff_tok:
        print("注意: OWNER_TOKEN / STAFF_TOKEN が未設定のため開発用の固定値を使います(公開はしないでください)", file=sys.stderr)
        owner_tok, staff_tok = owner_tok or "dev-owner", staff_tok or "dev-staff"
    owner_dir, staff_dir = f"o-{owner_tok}", f"s-{staff_tok}"

    out = Path(args.out)
    (out / owner_dir).mkdir(parents=True, exist_ok=True)
    (out / staff_dir).mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(
        '<!doctype html><meta charset="utf-8"><meta name="robots" content="noindex"><title>Not found</title><p>Not found</p>',
        encoding="utf-8")
    (out / "robots.txt").write_text("User-agent: *\nDisallow: /\n", encoding="utf-8")

    staff_names = sorted({s.staff for s in shifts})

    # ---- ICS ----
    def res_items(pid: str) -> list[dict]:
        items = []
        for r in reservations[pid]:
            via = "・".join(SOURCES[s] for s in sorted(r.sources))
            items.append({"uid": f"res|{pid}|{r.start}|{r.end}", "summary": f"{pname[pid]} 予約", "description": f"経由: {via}",
                          "start": r.start, "end": r.end})
        return items

    all_res = [it for p in props for it in res_items(p["id"])]
    (out / owner_dir / "reservations.ics").write_text(make_ics("予約(全物件)", all_res, now), encoding="utf-8", newline="")
    prop_files = []
    for p in props:
        fn = f"prop-{p['id']}.ics"
        (out / owner_dir / fn).write_text(make_ics(f"予約 {p['name']}", res_items(p["id"]), now), encoding="utf-8", newline="")
        prop_files.append({"name": p["name"], "file": fn})
    clean_all = [cleaning_item(c, pname[c.prop]) for c in cleanings]
    cleaning_ics = make_ics("清掃(全物件)", clean_all, now)
    (out / owner_dir / "cleaning.ics").write_text(cleaning_ics, encoding="utf-8", newline="")
    (out / staff_dir / "cleaning.ics").write_text(cleaning_ics, encoding="utf-8", newline="")
    staff_files = []
    for name in staff_names:
        items = []
        for c in cleanings:
            for s in c.shifts:
                if s.staff == name:
                    items.append(cleaning_item(c, pname[c.prop], s))
        fn = f"staff-{slug(name)}.ics"
        (out / staff_dir / fn).write_text(make_ics(f"清掃 {name}", items, now), encoding="utf-8", newline="")
        staff_files.append({"name": name, "file": fn})

    # ---- HTML ----
    def cleaning_json(c: Cleaning) -> dict:
        return {"p": c.prop, "d": c.day.isoformat(), "same": c.same_day,
                "next": c.next_checkin.isoformat() if c.next_checkin else None,
                "shifts": [{"staff": s.staff, "start": s.start if valid_time(s.start) else "",
                            "end": s.end if valid_time(s.end) else "", "note": s.note} for s in c.shifts],
                "extra": c.extra}

    base = {"title": cfg.get("title", "民泊カレンダー"), "generated": now.isoformat(), "today": today.isoformat(),
            "properties": [{"id": p["id"], "name": p["name"], "color": p["color"]} for p in props],
            "cleanings": [cleaning_json(c) for c in cleanings]}

    owner_data = dict(base)
    owner_data["reservations"] = {
        pid: [{"s": r.start.isoformat(), "e": r.end.isoformat(), "src": sorted(r.sources)}
              for r in rs if r.end >= lo and r.start <= hi] for pid, rs in reservations.items()}
    owner_data["blocks"] = {
        pid: [{"s": b.start.isoformat(), "e": b.end.isoformat()} for b in bs if b.end >= lo and b.start <= hi]
        for pid, bs in blocks.items()}
    owner_data["feeds"] = feed_status
    owner_data["warnings"] = warnings
    owner_data["links"] = {"reservations": "reservations.ics", "cleaning": "cleaning.ics", "props": prop_files,
                           "staff_dir": staff_dir, "staff_files": staff_files, "demo": bool(args.demo)}

    staff_data = dict(base)
    staff_data["staff_names"] = staff_names
    staff_data["links"] = {"cleaning": "cleaning.ics", "staff_files": staff_files}

    template = (ROOT / "templates" / "app.html").read_text(encoding="utf-8")

    def render(mode: str, data: dict) -> str:
        blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
        return (template.replace("__MODE__", mode).replace("__TITLE__", data["title"]).replace("__DATA__", blob))

    (out / owner_dir / "index.html").write_text(render("owner", owner_data), encoding="utf-8")
    (out / staff_dir / "index.html").write_text(render("staff", staff_data), encoding="utf-8")

    bad = [f for f in feed_status if f["status"] != "ok"]
    print(f"物件{len(props)}件 / 予約{sum(len(v) for v in reservations.values())}件 / 清掃{len(cleanings)}件 / "
          f"取得失敗または古いデータ{len(bad)}件 / 警告{len(warnings)}件")
    for w in warnings:
        print("警告:", w, file=sys.stderr)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site")
    ap.add_argument("--demo", action="store_true", help="デモデータで生成する")
    ap.add_argument("--now", help="テスト用: 現在日時を固定(ISO形式)")
    return build(ap.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
