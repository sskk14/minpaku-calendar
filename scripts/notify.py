#!/usr/bin/env python3
"""朝のカレンダー画像をDiscordに投稿する。

build.py が作ったオーナー用ページ(site/o-*/index.html)を「#shot」の画像用表示でスクリーンショットし、
余白を切り落として、Discordのウェブフックに投稿する。

使い方:
    python scripts/notify.py --site site --summary summary.json            # 投稿する(DISCORD_WEBHOOK_URL が必要)
    python scripts/notify.py --site site --summary summary.json --dry-run --out shot.png   # 画像を作るだけ
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date
from pathlib import Path

WD = ["月", "火", "水", "木", "金", "土", "日"]
CHROME_NAMES = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"]


def find_chrome() -> str:
    for name in CHROME_NAMES:
        path = shutil.which(name)
        if path:
            return path
    raise RuntimeError("Chrome が見つかりません(GitHubのUbuntu環境には標準で入っています)")


def screenshot(html: Path, out_png: Path, width: int = 1200, height: int = 3200) -> None:
    cmd = [find_chrome(), "--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars",
           f"--window-size={width},{height}", "--virtual-time-budget=5000", f"--screenshot={out_png}",
           f"file://{html.resolve()}#shot"]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if not out_png.exists() or out_png.stat().st_size == 0:
        raise RuntimeError("スクリーンショットを作れませんでした: " + (res.stderr or "")[-300:])


def crop_whitespace(png: Path, pad: int = 24) -> tuple[int, int]:
    """ページ下の余白を切り落とす。戻り値は切り取り後の(幅, 高さ)。"""
    from PIL import Image, ImageChops

    im = Image.open(png).convert("RGB")
    bg = im.getpixel((2, im.height - 2))
    bbox = ImageChops.difference(im, Image.new("RGB", im.size, bg)).getbbox()
    if bbox is None:
        raise RuntimeError("画像が空です")
    if bbox[3] >= im.height - 4:
        print("注意: 内容が画像の高さを超えた可能性があります(下が切れていないか確認してください)", file=sys.stderr)
    bottom = min(im.height, bbox[3] + pad)
    im.crop((0, 0, im.width, bottom)).save(png, optimize=True)
    return im.width, bottom


def build_message(summary: dict) -> str:
    d = date.fromisoformat(summary["today"])
    today_list, tomorrow_list = summary["clean_today"], summary["clean_tomorrow"]

    def count(lst: list) -> str:
        todo = sum(1 for c in lst if not c["staff"])
        return f"{len(lst)}件" + (f"(担当未定 {todo}件)" if todo else "")

    lines = [f"**{d.month}/{d.day}({WD[d.weekday()]}) 民泊カレンダー**",
             f"今日の清掃: {count(today_list)} / 明日の清掃: {count(tomorrow_list)}"]
    for key, name in (("assist_today", "今日"), ("assist_tomorrow", "明日")):
        lst = summary.get(key) or []
        if lst:
            lines.append(f"{name}のアシスタント: " + "、".join(x["staff"] for x in lst))
    if summary.get("unassigned_soon"):
        lines.append(f"⚠ 3日以内に、担当が決まっていない清掃が {summary['unassigned_soon']}件 あります")
    return "\n".join(lines)


def multipart(fields: dict[str, str], file_field: str, filename: str, data: bytes, ctype: str) -> tuple[bytes, str]:
    boundary = "----minpaku" + uuid.uuid4().hex
    out = b""
    for name, value in fields.items():
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n'
                f"Content-Type: application/json\r\n\r\n{value}\r\n").encode("utf-8")
    out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n").encode("utf-8") + data + b"\r\n"
    out += f"--{boundary}--\r\n".encode("utf-8")
    return out, f"multipart/form-data; boundary={boundary}"


def post_to_discord(webhook: str, png: bytes, content: str, filename: str = "calendar.png", retries: int = 3) -> None:
    payload = json.dumps({"content": content, "allowed_mentions": {"parse": []},
                          "attachments": [{"id": 0, "filename": filename}]}, ensure_ascii=False)
    body, ctype = multipart({"payload_json": payload}, "files[0]", filename, png, "image/png")
    for attempt in range(retries + 1):
        req = urllib.request.Request(webhook, data=body, method="POST",
                                     headers={"Content-Type": ctype, "User-Agent": "minpaku-calendar/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30):
                return
        except urllib.error.HTTPError as e:  # URL(トークン入り)は表示しない
            detail = e.read().decode("utf-8", errors="replace")[:300]
            if e.code == 429 and attempt < retries:
                try:
                    wait = float(json.loads(detail).get("retry_after", 2))
                except (ValueError, TypeError):
                    wait = 2.0
                time.sleep(min(wait, 30) + 0.5)
                continue
            raise RuntimeError(f"Discordが投稿を受け付けませんでした(HTTP {e.code}): {detail}") from None
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
                continue
            raise RuntimeError(f"Discordに接続できませんでした: {type(e).__name__}") from None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", default="site", help="build.py の出力フォルダ")
    ap.add_argument("--summary", required=True, help="build.py --summary で作ったJSON")
    ap.add_argument("--out", default="shot.png", help="画像の保存先")
    ap.add_argument("--dry-run", action="store_true", help="投稿せず、画像だけ作る")
    ap.add_argument("--requests", help="build.py --requests で書き出したJSON。指定すると、投稿のあとに、その書き込みへ 📷 を付ける")
    args = ap.parse_args(argv)

    pages = glob.glob(os.path.join(args.site, "o-*", "index.html"))
    if len(pages) != 1:
        print(f"オーナー用ページが1つ見つかりません({len(pages)}件)。先に build.py を実行してください。", file=sys.stderr)
        return 1
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook and not args.dry_run:
        print("DISCORD_WEBHOOK_URL が未設定です。README の手順で Secrets に登録してください。", file=sys.stderr)
        return 1

    summary = json.loads(Path(args.summary).read_text(encoding="utf-8"))
    out = Path(args.out)
    screenshot(Path(pages[0]), out)
    w, h = crop_whitespace(out)
    print(f"画像を作りました({w}x{h})")
    if args.dry_run:
        return 0
    post_to_discord(webhook, out.read_bytes(), build_message(summary))
    print("Discordに投稿しました")
    if args.requests and Path(args.requests).exists():
        token, channel = os.environ.get("DISCORD_BOT_TOKEN", "").strip(), os.environ.get("DISCORD_CHANNEL_ID", "").strip()
        ids = json.loads(Path(args.requests).read_text(encoding="utf-8")).get("ids", [])
        if token and channel and ids:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import discord_shifts as ds
            ds.mark_done(token, channel, ids)
            print(f"依頼の書き込み{len(ids)}件に 📷 を付けました")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        print("エラー:", e, file=sys.stderr)
        sys.exit(1)
