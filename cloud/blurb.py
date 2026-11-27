#!/usr/bin/env python3
"""用资源站自己的 `vod_content` / `vod_actor` / `vod_director` 补「简介 + 演职人员」。

为什么不走豆瓣：2026-11-26 实测豆瓣在本机会封 IP —— 抓到约 200 部后所有通道
（`m.douban.com` 手机页、`subject_abstract`、`api.douban.com`）全部 302 到
`sec.douban.com` 验证页，403 且要等冷却。而资源站的 CMS 详情接口本来就带简介和演员，
没有反爬、按 ids 批量取（一次 60 个），覆盖率还高。

sid 映射直接从 `out/split/upsert_v3.links.sql` 里拿（match.py 已经算好了
sid ↔ (site, vod_id)），不用重跑聚合。

产物 `out/enrich_cms.jsonl`，然后用 `enrich.py --sql-out` 或本文件 `--sql-out` 生成
`out/enrich.sql`（`INSERT INTO subject_enrich`，结构与豆瓣那套完全一致）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cfpin  # Cloudflare 前置站点的 DNS 钉 IP

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t\u3000]+")
LINK_RE = re.compile(r"\('([^']*)','([^']*)','([^']*)','")
UA = "Mozilla/5.0 (Linux; Android 12; SM-G9910) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
BATCH = 20  # CMS 的 `ids` 批量最多返回 limit（默认 20）条，超过就被截断，所以按 20 切


def clean(html: str) -> str:
    text = TAG_RE.sub("\n", html or "")
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
    lines = [WS_RE.sub(" ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln).strip()


def read_links(sql_path: str) -> dict[str, list[tuple[str, str, int]]]:
    """sid -> [(site, vod_id, ep_count)]，同一部片子按「集数多的站优先」排序。

    links 元组形如 `('26326455','wujin','25021','exact_id',1.0,'approved',715,'…','…')`。
    """
    text = open(sql_path, encoding="utf-8").read()
    out: dict[str, list[tuple[str, str, int]]] = {}
    pat = re.compile(r"VALUES \('([^']*)','([^']*)','([^']*)','[^']*',[^,]*,'[^']*',(\d+),")
    for m in pat.finditer(text):
        sid, site, vid, eps = m.group(1), m.group(2), m.group(3), int(m.group(4))
        out.setdefault(sid, []).append((site, vid, eps))
    for rows in out.values():
        rows.sort(key=lambda r: -r[2])
    return out


def load_sources() -> dict[str, str]:
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, "..", "movie-data", "sources.json")
    items = json.load(open(path, encoding="utf-8"))
    out = {}
    for s in items:
        if s.get("enabled") and s.get("api"):
            out[s["key"]] = s["api"]
    return out


NAME_SPLIT = re.compile(r"[,，/、|]+")


def _names(raw: str) -> list[str]:
    out = []
    for chunk in NAME_SPLIT.split(raw or ""):
        name = chunk.strip()
        if not name or name in ("未知", "更多", "更多..."):
            continue
        if len(name) > 16 or "更多" in name:
            continue
        out.append(name)
    return out


def parse_vod(vod: dict) -> dict:
    summary = clean(vod.get("vod_content") or vod.get("vod_blurb") or "")[:4000]
    cast = [{"name": n, "role": "导演"} for n in _names(vod.get("vod_director") or "")]
    cast += [{"name": n, "role": "演员"} for n in _names(vod.get("vod_actor") or "")]
    return {"summary": summary, "cast": cast[:12]}


def fetch_ids(api: str, ids: list[str]) -> dict[str, dict]:
    """按 ids 批量取详情；批量被 WAF 拦（wujin 见下）就退回逐个取。"""
    url = api.rstrip("/")
    try:
        r = requests.get(url, params={"ac": "detail", "ids": ",".join(ids)},
                         timeout=25, headers={"User-Agent": UA})
        if r.status_code == 200:
            out = {}
            for vod in (r.json().get("list") or []):
                vid = str(vod.get("vod_id") or "")
                if vid:
                    out[vid] = parse_vod(vod)
            if out:
                return out
    except Exception:  # noqa: BLE001
        pass
    if len(ids) == 1:
        return {}
    # 单个取：一次 1 个 id，慢但从不被拦
    out = {}
    for vid in ids:
        try:
            r = requests.get(url, params={"ac": "detail", "ids": vid}, timeout=25,
                             headers={"User-Agent": UA})
            if r.status_code != 200:
                continue
            for vod in (r.json().get("list") or []):
                key = str(vod.get("vod_id") or "")
                if key:
                    out[key] = parse_vod(vod)
        except Exception:  # noqa: BLE001
            continue
    return out


def fetch_page(api: str, pg: int) -> tuple[dict[str, dict], int]:
    """取一页 `ac=detail`，返回 ({vod_id: info}, pagecount)。"""
    for attempt in range(3):
        try:
            r = requests.get(api, params={"ac": "detail", "pg": pg}, timeout=25,
                             headers={"User-Agent": UA})
            if r.status_code != 200:
                time.sleep(1.0 + attempt)
                continue
            data = r.json()
        except Exception:  # noqa: BLE001
            time.sleep(1.0 + attempt)
            continue
        out = {}
        for vod in data.get("list") or []:
            vid = str(vod.get("vod_id") or "")
            if vid:
                out[vid] = parse_vod(vod)
        return out, int(data.get("pagecount") or 0)
    return {}, 0


def crawl_site(site: str, api: str, want: set[str], workers: int) -> dict[str, dict]:
    """翻完整个站目录，只保留 `want`。

    只对 `--crawl-sites` 里的站用（默认 wujin）：它的 WAF 拦 `ids=1,2,3` 这种逗号多值，
    逐个取又太慢；翻页每页 20 条反而最快。
    """
    first, pagecount = fetch_page(api, 1)
    got = {vid: info for vid, info in first.items() if vid in want}
    if pagecount <= 1:
        print(f"[blurb] {site}: 1 页，命中 {len(got)}", flush=True)
        return got
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(fetch_page, api, pg) for pg in range(2, pagecount + 1)]
        for n, fut in enumerate(as_completed(futs), 1):
            rows, _ = fut.result()
            for vid, info in rows.items():
                if vid in want:
                    got[vid] = info
            if n % 200 == 0:
                print(f"[blurb] {site}: {n}/{pagecount - 1} 页，命中 {len(got)}/{len(want)}", flush=True)
    print(f"[blurb] {site}: 共 {pagecount} 页，命中 {len(got)}/{len(want)}", flush=True)
    return got


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--links-sql", default="out/split/upsert_v3.links.sql")
    ap.add_argument("--out", default="out/enrich_cms.jsonl")
    ap.add_argument("--cache", default="", help="断点缓存（默认 <out 去掉扩展名>.raw.jsonl），每抓到一条就追加")
    ap.add_argument("--sql-out", default="")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 部片子（调试用）")
    ap.add_argument("--crawl-sites", default="",
                    help="这些站用「翻页」而不是 ids 批量（wujin 会 429，别开）")
    ap.add_argument("--skip-sites", default="wujin",
                    help="这些站整站跳过；wujin 的 WAF 对 ids 逗号多值 403、翻页并发会 429")
    args = ap.parse_args()

    by_sid = read_links(args.links_sql)
    print(f"[blurb] {len(by_sid)} 部片子、{sum(len(v) for v in by_sid.values())} 条线路", flush=True)
    if args.limit:
        by_sid = dict(list(by_sid.items())[: args.limit])

    sources = load_sources()
    cfpin.pin_hosts([cfpin.from_url(u) for u in sources.values()], log=lambda m: print(m, flush=True))

    # 每部片子取所有线路的 vod_id：某个站缺简介/被限流时，还能用别的站补上
    need: dict[str, list[str]] = {}
    seen: dict[str, set[str]] = {}
    for sid, rows in by_sid.items():
        for site, vid, _ in rows:
            bucket = seen.setdefault(site, set())
            if vid in bucket:
                continue
            bucket.add(vid)
            need.setdefault(site, []).append(vid)

    skip = {s.strip() for s in args.skip_sites.split(",") if s.strip()}
    info: dict[tuple[str, str], dict] = {}
    # 断点缓存：每抓到一条就追加写盘。以前只在全部跑完才写最终 jsonl，
    # 中途被站点 502 / 断网 / 杀进程打断，几个小时的成果会一起丢。
    cache_path = args.cache or (os.path.splitext(args.out)[0] + ".raw.jsonl")
    if os.path.exists(cache_path):
        try:
            for line in open(cache_path, encoding="utf-8"):
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                info[(row["site"], row["vid"])] = row
        except Exception as exc:  # 半行/损坏就当没有，不阻断
            print(f"[blurb] 缓存读不完（{exc}），忽略已有部分", flush=True)
        print(f"[blurb] 缓存里已有 {len(info)} 条（{cache_path}）", flush=True)
    cache_fh = open(cache_path, "a", encoding="utf-8", newline="\n")

    def remember(site: str, vid: str, row: dict) -> None:
        info[(site, vid)] = row
        cache_fh.write(json.dumps({"site": site, "vid": vid, "summary": row.get("summary", ""),
                                   "cast": row.get("cast", [])}, ensure_ascii=False) + "\n")
        cache_fh.flush()

    t0 = time.time()
    crawl_sites = {s.strip() for s in args.crawl_sites.split(",") if s.strip()}
    for site, vids in need.items():
        api = sources.get(site)
        if not api:
            print(f"[blurb] 站点 {site} 没有 api，跳过 {len(vids)} 条", flush=True)
            continue
        if site in skip:
            print(f"[blurb] 跳过 {site}（{len(vids)} 条，参数 --skip-sites）", flush=True)
            continue
        # 先探一条：站点整站 502 / WAF 拦截时（maotai 反复出现），
        # 不探就往下跑会把 1200 多批全试一遍，白等一小时。
        if not fetch_ids(api, vids[:1]):
            print(f"[blurb] {site}: 探测拿不到数据（整站 502/WAF？），跳过 {len(vids)} 条", flush=True)
            continue
        if site in crawl_sites:
            for vid, row in crawl_site(site, api, set(vids), args.workers).items():
                remember(site, vid, row)
            continue
        todo = [v for v in vids if (site, v) not in info]
        if len(todo) < len(vids):
            print(f"[blurb] {site}：缓存命中 {len(vids) - len(todo)} 条，只需抓 {len(todo)} 条", flush=True)
        batches = [todo[i:i + BATCH] for i in range(0, len(todo), BATCH)]
        got = 0
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [pool.submit(fetch_ids, api, batch) for batch in batches]
            for n, fut in enumerate(as_completed(futs), 1):
                for vid, row in fut.result().items():
                    remember(site, vid, row)
                    got += 1
                if n % 100 == 0 or n == len(batches):
                    rate = got / max(1e-6, time.time() - t0)
                    print(f"[blurb] {site}: {n}/{len(batches)} 批，命中 {got}/{len(vids)}，"
                          f"总速度 {rate:.1f}/s", flush=True)

    rows = []
    miss = 0
    for sid, links in by_sid.items():
        best = None
        for site, vid, _ in links:
            cand = info.get((site, vid))
            if cand and (best is None or len(cand["summary"]) > len(best["summary"])):
                best = cand
        if not best or (not best["summary"] and not best["cast"]):
            miss += 1
            continue
        rows.append({
            "sid": sid,
            "douban_id": sid if sid.isdigit() else "",
            "summary": best["summary"],
            "cast": best["cast"],
            "rating": None,
        })

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[blurb] 写入 {len(rows)} 条，无简介/演员 {miss} 条 -> {args.out}", flush=True)

    if args.sql_out:
        from enrich import build_sql
        n = build_sql(rows, args.sql_out)
        print(f"[blurb] SQL {args.sql_out}：{n} 行", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
