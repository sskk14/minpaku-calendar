#!/usr/bin/env python3
"""Discordの専用チャンネルへの書き込みから、清掃シフトを読み取る。

書き込みの書式(1行に1件。1つの書き込みに何行書いてもよい):
    12/5 水前寺2F 太郎 清掃
    12/5 水前寺2F 太郎・花子 10:00-14:00 清掃
    2027/1/8 物件03 次郎

・日付 / 物件名(config.yml の name か id) / 担当(ニックネーム) は必須。時刻の範囲と「清掃」の語は省略できます。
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


def norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text or "")


def parse_line(line: str, props: list[dict], today: date):
    """1行を読む。戻り値: None(関係のない雑談) / ("ng", 理由) / ("ok", [行の辞書...])"""
    text = norm(line).strip()
    if not text:
        return None
    dm = DATE_RE.search(text)
    if not dm and "清掃" not in text:
        return None  # 雑談は無視する
    if not dm:
        return ("ng", "日付が読み取れません")
    tm = TIME_RE.search(text)
    start = end = ""
    if tm:
        h1, m1, h2, m2 = (int(x) for x in tm.groups())
        if h1 > 23 or h2 > 23 or m1 > 59 or m2 > 59:
            return ("ng", "時刻が読み取れません")
        start, end = f"{h1:02d}:{m1:02d}", f"{h2:02d}:{m2:02d}"
        text = text[:tm.start()] + " " + text[tm.end():]
        dm = DATE_RE.search(text)  # 時刻を除いたあとで、もう一度日付を探す
        if not dm:
            return ("ng", "日付が読み取れません")
    y, mo, d = dm.group(1), int(dm.group(2)), int(dm.group(3))
    try:
        if y:
            day = date(int(y), mo, d)
        else:
            day = date(today.year, mo, d)
            if day < today - timedelta(days=60):
                day = date(today.year + 1, mo, d)
    except ValueError:
        return ("ng", "日付が正しくありません")
    rest = text[:dm.start()] + " " + text[dm.end():]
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
    if not found:
        return ("ng", "物件名が読み取れません(config.yml の物件名と同じ書き方にしてください)")
    rest = re.sub(r"清掃|掃除|クリーニング", " ", rest)
    rest = re.sub(r"[\s　]+", " ", rest).strip(" 　:：-–—,，、")
    names = [s.strip() for s in STAFF_SPLIT.split(rest) if s.strip()]
    if not names:
        return ("ng", "担当者の名前がありません")
    return ("ok", [{"date": day.isoformat(), "property": found["id"], "staff": n, "start": start, "end": end}
                   for n in names])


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
    w.writerow(["date", "property", "staff", "start", "end", "note"])
    seen = set()
    for r in rows:
        key = (r["date"], r["property"], r["staff"])
        if key in seen:
            continue  # 同じ内容が重なっていても1件にする
        seen.add(key)
        w.writerow([r["date"], r["property"], r["staff"], r["start"], r["end"], ""])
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


def read_shifts(token: str, channel: str, props: list[dict], today: date, warnings: list[str]):
    """戻り値: (CSV文章, [(メッセージID, 付けたい絵文字 or None, 既についている自分のリアクション)])"""
    msgs = fetch_messages(token, channel)
    humans = [m for m in msgs if not (m.get("author") or {}).get("bot")]
    if humans and all(not (m.get("content") or "") and not m.get("attachments") for m in humans):
        warnings.append("Discordの書き込みの本文を読めません。開発者ポータルでボットの「Message Content Intent」をオンにしてください")
    rows: list[dict] = []
    todo = []
    for m in sorted(humans, key=lambda m: m["id"]):  # 古い順
        r, bad = judge_message(m.get("content") or "", props, today)
        rows += r
        want = NG if bad else (OK if r else None)
        mine = {x["emoji"]["name"] for x in (m.get("reactions") or []) if x.get("me")}
        todo.append((m["id"], want, mine))
        if bad:
            snippet = norm(m.get("content") or "").replace("\n", " ")[:30]
            warnings.append(f"Discordの書き込み「{snippet}」: {bad[0]}")
    return rows_to_csv(rows), todo


def acknowledge(token: str, channel: str, todo: list, limit: int = 30) -> None:
    """読み取れた/読み取れなかったことをリアクションで知らせる。失敗しても処理は続ける。"""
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
        except RuntimeError:
            return  # 権限がない場合など。シフトの反映は止めない
