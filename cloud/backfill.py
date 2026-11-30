"""按页回补某个站的历史数据（只抓取、只写本地 raw，不碰 D1）。

用途：hhzy 这类「全量 12 万条、但我们只抓过 180 天」的站，需要分段把历史补进库。
按 `ac=detail&pg=N` 翻页，用 fetch.normalize 归一化，输出和 fetch.py 同结构的 raw.json。

示例：
    python backfill.py --site hhzy --from-page 1 --to-page 1500 --out out/raw_hhzy_b1.json
"""

import argparse
import json
import os
import random
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import cfpin
from common import get_json, log, now_iso
from fetch import load_sources, normalize


def fetch_page(api, pg, tries=3):
    for attempt in range(1, tries + 1):
        try:
            data = get_json(api, {"ac": "detail", "pg": pg})
            return data.get("list") or []
        except Exception as exc:  # noqa: BLE001
            log(f"  pg={pg} 第 {attempt} 次失败：{exc}")
            if attempt == 2:
                try:
                    cfpin.repin(urllib.parse.urlparse(api).hostname or "")
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(1.2 * attempt)
    return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--site", required=True, help="sources.json 里的 key")
    ap.add_argument("--from-page", type=int, default=1)
    ap.add_argument("--to-page", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--sleep", type=float, default=0.2, help="每页之间的抖动上限（秒）")
    ap.add_argument("--workers", type=int, default=4, help="并发页数；429 就调小")
    args = ap.parse_args()

    sources = {s["key"]: s for s in load_sources()}
    src = sources.get(args.site)
    if not src:
        raise SystemExit(f"sources.json 里没有 {args.site}（或未 enabled）")
    api = src["api"]
    host = urllib.parse.urlparse(api).hostname or ""
    try:
        cfpin.pin_hosts([host], log=log)
    except Exception as exc:  # noqa: BLE001
        log(f"[cfpin] 跳过：{exc}")

    pages = list(range(args.from_page, args.to_page + 1))
    items, seen = [], set()
    t0 = time.time()

    # 断点缓存：每抓到一条就追加一行 JSON，进程被杀也不丢；重启会自动跳过已抓到的
    progress = args.out + ".jsonl"
    if os.path.exists(progress):
        with open(progress, encoding="utf-8") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if row.get("vod_id") and row["vod_id"] not in seen:
                    seen.add(row["vod_id"])
                    items.append(row)
        log(f"断点缓存里已有 {len(items)} 条 -> {progress}")
    pf = open(progress, "a", encoding="utf-8")

    def work(pg):
        time.sleep(random.uniform(0, args.sleep))
        return pg, fetch_page(api, pg)

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for done, (pg, page) in enumerate(pool.map(work, pages), 1):
            for vod in page:
                row = normalize(args.site, vod)
                if row and row["vod_id"] not in seen:
                    seen.add(row["vod_id"])
                    items.append(row)
                    pf.write(json.dumps(row, ensure_ascii=False) + "\n")
            pf.flush()
            if done % 50 == 0 or done == len(pages):
                cost = time.time() - t0
                rate = done / max(cost, 1e-6) * 60
                log(f"  已完成 {done}/{len(pages)} 页，累计 {len(items)} 条，"
                    f"{cost:.0f}s（{rate:.0f} 页/分）")
    pf.close()

    payload = {
        "generated_at": now_iso(),
        # 回补的是历史，按「很久以前」记：match 里 stale 判定不会把它们当新片
        "window_hours": 0,
        "backfill": {"site": args.site, "from_page": args.from_page, "to_page": args.to_page},
        "items": items,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    log(f"完成：{len(items)} 条 -> {args.out}（{time.time() - t0:.0f}s）")


if __name__ == "__main__":
    main()

