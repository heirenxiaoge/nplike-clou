#!/usr/bin/env python3
"""豆瓣 enrich（备用通道，2026-11-26 已被豆瓣封 IP，日常请用 blurb.py）。

⚠️ 2026-11-26 实测：以 1.5/s 的节奏抓了约 200 部之后，豆瓣把本机 IP 拉黑，
   所有通道（手机页 / `subject_abstract` / `api.douban.com`）全部 302 到
   `sec.douban.com` 并返回 403，冷却时间未知。所以**默认参数已降为 1 线程 / delay 3s**，
   且真正的 enrich 主通道换成了 `blurb.py`（资源站 CMS 自带 `vod_content`/`vod_actor`，
   无反爬、覆盖全库）。

豆瓣 enrich：只补详情页需要的两块——剧情简介 + 演职人员。

通道（封禁前实测）：
  - `movie.douban.com/subject/<id>/` 桌面页直接 302 到 sec.douban.com 反爬页；
  - `movie.douban.com/j/subject_abstract?subject_id=<id>` 可用，给导演/主演/评分/类型；
  - `m.douban.com/movie/subject/<id>/` 手机页可用，`<section class="subject-intro">`
    里的 `<p>` 就是完整简介（桌面页拿不到的那段）。
所以每部片子两个请求：手机页拿简介、abstract 拿演职人员。

sid 就是豆瓣 id（match.py 里 `sid = str(row["douban_id"])`），所以从
`out/split/upsert_v3.subjects.sql` 里抓 `('<数字>'` 开头的元组就够了，不用重跑聚合。

断点续跑：输出 jsonl 里已有的 sid 直接跳过；中途被豆瓣限流也不会白跑。
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

UA_POOL = [
    "Mozilla/5.0 (Linux; Android 12; SM-G9910) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1",
]
MOBILE = "https://m.douban.com/movie/subject/%s/"
ABSTRACT = "https://movie.douban.com/j/subject_abstract?subject_id=%s"

INTRO_RE = re.compile(r'<section class="subject-intro">(.*?)</section>', re.S)
P_RE = re.compile(r"<p[^>]*>(.*?)</p>", re.S)
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"[ \t\u3000]+")

_lock = threading.Lock()
# 进度心跳：主循环每拿到一条就更新，看门狗线程据此判断是否卡死
_last_progress = time.time()


def _install_resolve_guard(seconds: float = 5.0) -> None:
    """给 `socket.getaddrinfo` 加超时。

    2026-11-26 实测：豆瓣的解析偶尔会永久挂住（connect/read 的 timeout 管不到 DNS），
    整个进程就停在「200/8300」不动了。这里把解析丢到旁路线程里等 5 秒，超时当解析失败，
    requests 会抛 RequestException 进重试分支，不会拖死主循环。
    """
    original = socket.getaddrinfo

    def guarded(host, port, family=0, type=0, proto=0, flags=0):
        box: list = []

        def run():
            try:
                box.append(original(host, port, family, type, proto, flags))
            except BaseException as exc:  # noqa: BLE001 - 原样回传
                box.append(exc)

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(seconds)
        if not box:
            raise socket.gaierror(f"解析超时：{host}")
        if isinstance(box[0], BaseException):
            raise box[0]
        return box[0]

    socket.getaddrinfo = guarded


def _install_watchdog(stall_exit: float) -> None:
    """整轮超过 `stall_exit` 秒没有任何产出就退出（退出码 4），由外层循环重跑续上。

    线程卡在 C 层（DNS/SSL）时 Python 杀不掉，只能让进程自己退。
    """
    if stall_exit <= 0:
        return

    def watch():
        while True:
            time.sleep(5)
            if time.time() - _last_progress > stall_exit:
                print(f"[enrich] 卡住超过 {stall_exit:.0f}s，退出等重启（已保存的行不会丢）", flush=True)
                os._exit(4)

    threading.Thread(target=watch, daemon=True).start()


def clean(html: str) -> str:
    text = TAG_RE.sub("", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"')
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&#39;", "'")
    lines = [WS_RE.sub(" ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln).strip()


def get(session: requests.Session, url: str, tries: int = 3) -> requests.Response | None:
    for attempt in range(tries):
        try:
            r = session.get(url, timeout=20, headers={"User-Agent": random.choice(UA_POOL),
                                                     "Referer": "https://m.douban.com/"})
            if r.status_code == 200 and "sec.douban.com" not in r.url:
                return r
            if r.status_code in (403, 418, 429):
                time.sleep(2.0 + attempt * 3.0)
                continue
        except requests.RequestException:
            time.sleep(1.2 + attempt * 2.0)
    return None


def fetch_one(sid: str, delay: float) -> dict | None:
    session = requests.Session()
    time.sleep(random.uniform(delay * 0.6, delay * 1.4))
    row: dict = {"sid": sid, "douban_id": sid, "summary": "", "cast": [], "rating": None, "title": ""}

    page = get(session, MOBILE % sid)
    if page is not None:
        m = INTRO_RE.search(page.text)
        if m:
            paras = [clean(p) for p in P_RE.findall(m.group(1))]
            row["summary"] = "\n".join(p for p in paras if p)[:4000]
        t = re.search(r"<title>(.*?)</title>", page.text, re.S)
        if t:
            # 手机页标题是「步步惊心 - 电视剧 - 豆瓣」这种多行串，取第一段
            row["title"] = WS_RE.sub(" ", TAG_RE.sub("", t.group(1))).split(" - ")[0].strip()

    time.sleep(random.uniform(delay * 0.4, delay * 0.9))
    ab = get(session, ABSTRACT % sid)
    if ab is not None:
        try:
            sub = ab.json().get("subject") or {}
        except ValueError:
            sub = {}
        cast = []
        for name in sub.get("directors") or []:
            cast.append({"name": name, "role": "导演"})
        for name in sub.get("actors") or []:
            cast.append({"name": name, "role": "演员"})
        row["cast"] = cast[:12]
        try:
            row["rating"] = float(sub.get("rate") or 0) or None
        except (TypeError, ValueError):
            row["rating"] = None
        if not row["summary"] and sub.get("short_comment"):
            pass  # 短评不当简介用，宁可留空
    if not row["summary"] and not row["cast"]:
        return None
    return row


def load_done(path: str, skip_path: str = "") -> set[str]:
    done: set[str] = set()
    for src in (path, skip_path):
        if not src or not os.path.exists(src):
            continue
        with open(src, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    if src == path:
                        done.add(json.loads(line)["sid"])
                    else:
                        done.add(line)
                except (ValueError, KeyError):
                    continue
    return done


def read_sids(sql_path: str) -> list[str]:
    text = open(sql_path, encoding="utf-8").read()
    seen: dict[str, None] = {}
    for m in re.finditer(r"\('(\d{5,})',", text):
        seen.setdefault(m.group(1), None)
    return list(seen)


def build_sql(rows: list[dict], out_path: str, chunk: int = 200, max_bytes: int = 80000) -> int:
    """把 enrich 行写成 SQL。

    D1 单条 SQL 有 100KB 上限（超了报 `SQLITE_TOOBIG: statement too long`），
    而简介最长 4000 字、cast 也有几百字，按固定 200 行拼一条必然超。
    所以这里按**字节数**攒语句：超过 max_bytes 就先 flush 一条。
    """
    from match import sql_str  # 复用同一套转义

    lines = ["PRAGMA foreign_keys = ON;", "DELETE FROM subject_enrich;"]
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    pending: list[str] = []
    size = 0
    for r in rows:
        val = "(%s,%s,%s,%s,%s,%s)" % (
            sql_str(r["sid"]), sql_str(r["douban_id"]), sql_str(r["summary"] or None),
            sql_str(json.dumps(r["cast"], ensure_ascii=False)), r["rating"] if r["rating"] else "NULL",
            sql_str(now),
        )
        # +1 是逗号；必须按 **UTF-8 字节** 算，中文一个字 3 字节，
        # 按字符数算会严重低估（80000 字符 ≈ 200KB，D1 直接 SQLITE_TOOBIG）。
        nbytes = len(val.encode("utf-8")) + 1
        if pending and size + nbytes > max_bytes:
            lines.append("INSERT INTO subject_enrich(sid,douban_id,summary,cast_json,rating,updated_at) VALUES "
                         + ",".join(pending) + ";")
            pending, size = [], 0
        pending.append(val)
        size += nbytes
    if pending:
        lines.append("INSERT INTO subject_enrich(sid,douban_id,summary,cast_json,rating,updated_at) VALUES "
                     + ",".join(pending) + ";")
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(rows)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subjects-sql", default="out/split/upsert_v3.subjects.sql")
    ap.add_argument("--out", default="out/enrich.jsonl")
    ap.add_argument("--skip-out", default="out/enrich_skip.txt",
                    help="抓不到简介也没有演职人员的 sid 记在这里，后面不再重试")
    ap.add_argument("--workers", type=int, default=1,
                    help="并发数；豆瓣封 IP 后默认 1，别再往上加")
    ap.add_argument("--delay", type=float, default=3.0,
                    help="每个请求的平均间隔（秒）；被封过一次，默认放到 3s")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--sql-out", default="")
    ap.add_argument("--stall-exit", type=float, default=150.0,
                    help="超过这么多秒没有任何产出就退出（外层循环重跑续上）；0＝关闭")
    args = ap.parse_args()

    _install_resolve_guard()
    _install_watchdog(args.stall_exit)
    globals()["_last_progress"] = time.time()

    sids = read_sids(args.subjects_sql)
    done = load_done(args.out, args.skip_out)
    todo = [s for s in sids if s not in done]
    if args.limit:
        todo = todo[: args.limit]
    print(f"[enrich] 总条目 {len(sids)}，已做 {len(done)}，本轮 {len(todo)}", flush=True)

    ok = fail = 0
    t0 = time.time()
    with open(args.out, "a", encoding="utf-8", newline="\n") as fh, \
            open(args.skip_out, "a", encoding="utf-8", newline="\n") as sfh, \
            ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fetch_one, sid, args.delay): sid for sid in todo}
        for n, fut in enumerate(as_completed(futs), 1):
            row = fut.result()
            globals()["_last_progress"] = time.time()
            with _lock:
                if row:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                    fh.flush()
                    ok += 1
                else:
                    # 记下来，别每轮都重抓同一批死条目
                    sfh.write(futs[fut] + "\n")
                    sfh.flush()
                    fail += 1
            if n % 100 == 0:
                rate = n / max(1e-6, time.time() - t0)
                print(f"[enrich] {n}/{len(todo)} ok={ok} fail={fail} {rate:.2f}/s "
                      f"剩余约 {(len(todo) - n) / max(rate, 1e-6) / 60:.0f} 分钟", flush=True)

    print(f"[enrich] 完成 ok={ok} fail={fail}", flush=True)
    if args.sql_out:
        rows = []
        with open(args.out, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        n = build_sql(rows, args.sql_out)
        print(f"[enrich] SQL {args.sql_out}：{n} 行", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
