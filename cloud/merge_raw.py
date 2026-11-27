#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把几份 fetch.py 产出的 raw json 合成一份，交给 match.py 一次成库。

用途：180 天全量窗口太大，一次跑 7 个站要好几个小时，中途断了前面白跑；
所以按站分成几批抓，各自落一份 raw，最后合并成一份（生成时间取最新，窗口取最大）。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from collections import Counter

ROOT = os.path.dirname(os.path.abspath(__file__))


def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inputs", nargs="+", required=True, help="要合并的 raw json")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    items: dict[tuple[str, str], dict] = {}
    window = 0
    generated = ""
    per_site: Counter = Counter()
    for path in args.inputs:
        if not os.path.exists(path):
            print(f"跳过（不存在）：{path}")
            continue
        payload = load(path)
        window = max(window, int(payload.get("window_hours") or 0))
        generated = max(generated, str(payload.get("generated_at") or ""))
        rows = payload.get("items") or []
        dup = 0
        for row in rows:
            key = (str(row.get("site") or ""), str(row.get("vod_id") or ""))
            if key in items:
                dup += 1
                continue
            items[key] = row
            per_site[key[0]] += 1
        print(f"{os.path.basename(path)}：{len(rows)} 条（重复 {dup}）")

    out = {
        "generated_at": generated or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "window_hours": window,
        "items": list(items.values()),
    }
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print(f"合并 {len(out['items'])} 条 -> {args.out}（窗口 {window}h，生成 {out['generated_at']}）")
    print("按站：" + "，".join(f"{k} {v}" for k, v in per_site.most_common()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
