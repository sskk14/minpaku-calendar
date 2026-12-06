#!/usr/bin/env python3
"""Discordの専用チャンネルへの書き込みから、清掃シフトを読み取る。

書き込みの書式(1行に1件。1つの書き込みに何行書いてもよい):
    12/5 水前寺2F 太郎 清掃
    12/5 水前寺2F 太郎・花子 10:00-14:00 清掃
    2027/1/8 物件03 次郎

    12/5 花子 アシスタント                   (アシスタントのシフト。全施設の担当なので、物件名は不要)
    12/5・12/8・12/12 水前寺2F 太郎         (日付をまとめて指定)
    12/1〜12/31 水前寺2F 太郎 全部          (期間内の、その物件の清掃すべてを太郎さんに)

・日付 / 物件名(config.yml の name か id) / 担当(ニックネーム) は必須。時刻の範囲と「清掃」の語は省略できます。
・「全部」の指定は、個別に書いたシフトがない清掃にだけ付きます。重なったときは、あとに書いたほうが優先です。
・読み取れた書き込みには ✅、読み取れなかった書き込みには ❓ を、ボットが付けます。
・書き込みを削除すると、そのシフトも消えます。編集すると、編集後の内容で読み直されます。
・ボットのトークンはログにも画面にも出しません。
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

API = os.environ.get("DISCORD_API_BASE", "https://discord.com/api/v10")
OK, NG = "✅", "❓"  # ✅ ❓
MAX_PAGES = 5  # 100件 x 5 = 直近500件まで読む

TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*[-~〜～ー–—]\s*(\d{1,2}):(\d{2})")
DATE_RE = re.compile(r"(?:(\d{4})\s*[/年.\-]\s*)?(\d{1,2})\s*[/月.\-]\s*(\d{1,2})\s*日?")
STAFF_SPLIT = re.compile(r"[、,，・/／&＆]+")
RANGE_SEP = re.compile(r"\s*(?:[~〜～\-–—ー]|から)\s*")
LIST_SEP = re.compile(r"\s*[、,，・]\s*")
ALL_WORDS = re.compile(r"全部|すべて|全て|毎回")
ASSIST_RE = re.compile(r"アシスタント|アシスト|補助")
COMMAND_RE = re.compile(r"^[!/]?\s*(カレンダー|calendar|cal)\s*$", re.IGNORECASE)
DONE = "\U0001F4F7"  # 📷 (画像を投稿したしるし)
COMMAND_WINDOW_HOURS = 6


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def _mk_day(y, mo: int, d: int, today: date, after: date | None = None) -> date:
    if y:
        return date(int(y), mo, d)
    if after is not None:  # 期間の終わりなど。年を省略したら、始まりの日より後になる年にする
        day = date(after.year, mo, d)
        return day if day >= after else date(after.year + 1, mo, d)
    day = date(today.year, mo, d)
    return day if day >= today - timedelta(days=60) else date(today.year + 1, mo, d)


def _dates(text: str, today: date):
    """文章の最初の日付(または「日付〜日付」「日付・日付…」)を読む。
    戻り値: (種類, 日付のリスト, 日付部分の終わりの位置)。種類は "one" / "list" / "range"。"""
    m = DATE_RE.search(text)
    if not m:
        return None
    first = _mk_day(m.group(1), int(m.group(2)), int(m.group(3)), today)
    days, end, kind = [first], m.end(), "one"
    while True:
        rest = text[end:]
        sm = RANGE_SEP.match(rest) if kind in ("one", "range") else None
        lm = LIST_SEP.match(rest) if kind in ("one", "list") else None
        sep = sm or lm
        if not sep:
            break
        nm = DATE_RE.match(rest[sep.end():])
        if not nm:
            break
        day = _mk_day(nm.group(1), int(nm.group(2)), int(nm.group(3)), today, after=days[-1] if sm else None)
        kind = "range" if sm else "list"
        days.append(day)
        end += sep.end() + nm.end()
        if sm:
            break  # 期間は、2つの日付で終わり
    return kind, days, m.start(), end


def parse_line(line: str, props: list[dict], today: date):
    """1行を読む。戻り値: None(関係のない雑談) / ("ng", 理由) / ("ok", [行の辞書...])"""
    text = norm(line).strip()
    if not text:
        return None
    if not DATE_RE.search(text) and "清掃" not in text and not ASSIST_RE.search(text):
        return None  # 雑談は無視する
    if not DATE_RE.search(text):
        return ("ng", "日付が読み取れません")
    tm = TIME_RE.search(text)
    start = end = ""
    if tm:
        h1, m1, h2, m2 = (int(x) for x in tm.groups())
        if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
            return ("ng", "時刻が読み取れません")
        start, end = f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}"
        text = text[:tm.start()] + " " + text[tm.end():]
        if not DATE_RE.search(text):
            return ("ng", "日付が読み取れません")
    try:
        got = _dates(text, today)
    except ValueError:
        return ("ng", "日付が正しくありません")
    kind, days, ds_, de_ = got
    rest = text[:ds_] + " " + text[de_:]
    is_assist = bool(ASSIST_RE.search(rest))
    rest = ASSIST_RE.sub(" ", rest)
    kind_val = "assist" if is_assist else ""
    is_all = bool(ALL_WORDS.search(rest))
    rest = ALL_WORDS.sub(" ", rest)
    if is_assist and kind == "range":
        return ("ng", "アシスタントは、期間では指定できません。日付を「12/5・12/8」のように並べてください")
    if kind == "range" and not is_all:
        return ("ng", "期間で指定するときは、最後に「全部」を付けてください(例: 12/1〜12/31 水前寺2F 太郎 全部)")
    if is_all and kind != "range":
        return ("ng", "「全部」を使うときは、期間(12/1〜12/31)で指定してください")
    if kind == "range" and days[1] < days[0]:
        return ("ng", "期間の終わりが、始まりより前です")
    # 物件: 名前(長いものを優先)→ id の順に探す
    low = rest.lower()
    found = None
    for p in sorted(props, key=lambda p: -len(norm(p["name"]))):
        k = norm(p["name"]).lower()
        if k and k in low:
            found, rest = p, rest[:low.index(k)] + " " + rest[low.index(k) + len(k):]
            break
    if not found:
        for p in sorted(props, key=lambda p: -len(p["id"])):
            k = p["id"].lower()
            if re.search(r"(?<![0-9a-z])" + re.escape(k) + r"(?![0-9a-z])", low):
                i = low.index(k)
                found, rest = p, rest[:i] + " " + rest[i + len(k):]
                break
    if not found and not is_assist:
        return ("ng", "物件名が読み取れません(config.yml の物件名と同じ書き方にしてください)")
    rest = re.sub(r"清掃|掃除|クリーニング", " ", rest)
    rest = re.sub(r"[\s　]+", " ", rest).strip(" 　:：-–—,，、")
    names = [x.strip() for x in STAFF_SPLIT.split(rest) if x.strip()]
    if not names:
        return ("ng", "担当者の名前がありません")
    out = []
    for n in names:
        if kind == "range":
            out.append({"date": days[0].isoformat(), "until": days[1].isoformat(), "property": found["id"] if found and not is_assist else "",
                        "staff": n, "start": start, "end": end, "kind": kind_val})
        else:
            for dd in days:
                out.append({"date": dd.isoformat(), "until": "", "property": found["id"] if found and not is_assist else "",
                            "staff": n, "start": start, "end": end, "kind": kind_val})
    return ("ok", out)


def judge_message(content: str, props: list[dict], today: date):
    """書き込み1件 → (行のリスト, 失敗した理由のリスト)"""
    rows, bad = [], []
    for line in (content or "").splitlines():
        r = parse_line(line, props, today)
        if r is None:
            continue
        if r[0] == "ok":
            rows += r[1]
        else:
            bad.append(r[1])
    return rows, bad


def rows_to_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["date", "property", "staff", "start", "end", "note", "until", "kind"])
    seen = set()
    for r in rows:
        key = (r["date"], r.get("until", ""), r["property"], r["staff"], r.get("kind", ""))
        if key in seen:
            continue  # 同じ内容が重なっていても1件にする
        seen.add(key)
        w.writerow([r["date"], r["property"], r["staff"], r["start"], r["end"], "", r.get("until", ""), r.get("kind", "")])
    return out.getvalue()


# ---------------------------------------------------------------------------
# Discord API(トークンは表示しない)
def api(method: str, path: str, token: str, retries: int = 2):
    for attempt in range(retries + 1):
        req = urllib.request.Request(API + path, method=method, headers={
            "Authorization": "Bot " + token, "User-Agent": "DiscordBot (minpaku-calendar, 1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                body = res.read().decode("utf-8")
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:200]
            if e.code == 429 and attempt < retries:
                try:
                    wait = float(json.loads(detail).get("retry_after", 1))
                except (ValueError, TypeError):
                    wait = 1.0
                time.sleep(min(wait, 20) + 0.3)
                continue
            hint = {401: "ボットのトークンが違います", 403: "ボットに権限がありません(チャンネルの閲覧・履歴の閲覧・リアクションの追加)",
                    404: "チャンネルIDが違うか、ボットがチャンネルに入っていません"}.get(e.code, "")
            raise RuntimeError(f"Discord API エラー(HTTP {e.code}) {hint}".strip()) from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"Discordに接続できませんでした: {type(e).__name__}") from None


def fetch_messages(token: str, channel: str, pages: int = MAX_PAGES) -> list[dict]:
    msgs: list[dict] = []
    before = None
    for _ in range(pages):
        q = "?limit=100" + (f"&before={before}" if before else "")
        chunk = api("GET", f"/channels/{urllib.parse.quote(channel)}/messages{q}", token)
        if not chunk:
            break
        msgs += chunk
        before = chunk[-1]["id"]
        if len(chunk) < 100:
            break
    return msgs


def is_recent(m: dict, hours: int = COMMAND_WINDOW_HOURS) -> bool:
    from datetime import datetime, timezone
    ts = m.get("timestamp")
    if not ts:
        return True
    try:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - t).total_seconds() <= hours * 3600


def read_shifts(token: str, channel: str, props: list[dict], today: date, warnings: list[str]):
    """戻り値: (CSV文章, [(メッセージID, 付けたい絵文字 or None, 既についている自分のリアクション)], [画像を求める書き込みのID])"""
    msgs = fetch_messages(token, channel)
    humans = [m for m in msgs if not (m.get("author") or {}).get("bot")]
    if humans and all(not (m.get("content") or "") and not m.get("attachments") for m in humans):
        warnings.append("Discordの書き込みの本文を読めません。開発者ポータルでボットの「Message Content Intent」をオンにしてください")
    plain: list[dict] = []
    ruled: list[list[dict]] = []
    todo = []
    commands: list[str] = []
    for m in sorted(humans, key=lambda m: m["id"]):  # 古い順
        content = m.get("content") or ""
        mine = {x["emoji"]["name"] for x in (m.get("reactions") or []) if x.get("me")}
        if COMMAND_RE.match(norm(content).strip()):
            if DONE not in mine and is_recent(m):
                commands.append(m["id"])
            continue
        r, bad = judge_message(content, props, today)
        plain += [x for x in r if not x.get("until")]
        if any(x.get("until") for x in r):
            ruled.append([x for x in r if x.get("until")])
        want = NG if bad else (OK if r else None)
        todo.append((m["id"], want, mine))
        if bad:
            snippet = norm(content).replace("\n", " ")[:30]
            warnings.append(f"Discordの書き込み「{snippet}」: {bad[0]}")
    rows = plain + [x for grp in reversed(ruled) for x in grp]  # 期間指定は、新しい書き込みが先(優先)
    return rows_to_csv(rows), todo, commands


def mark_done(token: str, channel: str, ids: list[str]) -> None:
    """画像を投稿した書き込みに 📷 を付けて、二重に投稿しないようにする。"""
    for mid in ids:
        api("PUT", f"/channels/{channel}/messages/{mid}/reactions/{urllib.parse.quote(DONE)}/@me", token)
        time.sleep(0.4)


def acknowledge(token: str, channel: str, todo: list, limit: int = 30) -> str:
    """読み取れた/読み取れなかったことをリアクションで知らせる。失敗しても処理は続ける。
    戻り値: 失敗の理由(成功なら空文字)"""
    n = 0
    for mid, want, mine in todo:
        if n >= limit:
            break
        try:
            for emoji in (OK, NG):
                if emoji in mine and emoji != want:
                    api("DELETE", f"/channels/{channel}/messages/{mid}/reactions/{urllib.parse.quote(emoji)}/@me", token)
                    n += 1
            if want and want not in mine:
                api("PUT", f"/channels/{channel}/messages/{mid}/reactions/{urllib.parse.quote(want)}/@me", token)
                n += 1
                time.sleep(0.4)
        except RuntimeError as e:
            return str(e)  # 権限がない場合など。シフトの反映は止めない
    return ""
