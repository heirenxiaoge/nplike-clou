#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 match.py 产出的大 SQL 按语句类型拆成几份，按「先能看、再能播、最后补细节」的顺序灌。

为什么要拆：D1 免费版每天只有 10 万行写入额度，一次全量 upsert（subjects 1.5 万 +
links 4 万 + subject_lines 4 万 + subject_tags 4 万 + facets 1 千）接近 14 万行，
一天灌不完，中途被限额打断时要保证「最影响体验的表」先落库：

  1. `subjects`  —— 列表、筛选、海报墙全靠它（不灌就是空库）
  2. `facets`    —— 筛选 chip 的分面统计
  3. `links`     —— 能不能播（has_play 由它算）
  4. `subject_lines` / `subject_tags` —— 详情页分集、语言筛选

每条语句都是单行（match.py 的 emit_sql 保证），所以按行切分安全。
"""
from __future__ import annotations

import argparse
import os
import re
from collections import Counter

ORDER = [
    ("subjects", re.compile(r"^INSERT INTO subjects", re.I)),
    ("links", re.compile(r"^INSERT INTO links", re.I)),
    ("lines", re.compile(r"^INSERT INTO subject_lines", re.I)),
    # 题材重建前要先清掉旧的 genre 标签，这条 DELETE 必须跟 INSERT 落在同一个桶里、
    # 而且排在 INSERT 之前（按文件顺序执行），否则旧标签清晚了会把新标签一起删掉。
    ("tags", re.compile(r"^(INSERT INTO subject_tags|DELETE FROM subject_tags)", re.I)),
    ("facets_clear", re.compile(r"^DELETE FROM facets", re.I)),
    ("facets", re.compile(r"^INSERT INTO facets", re.I)),
    ("other", None),
]


def classify(line: str) -> str:
    for name, pat in ORDER:
        if pat is None:
            continue
        if pat.search(line):
            return name
    return "other"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sql", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    buckets: dict[str, list[str]] = {name: [] for name, _ in ORDER}
    with open(args.sql, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("--"):
                continue
            buckets[classify(line)].append(line)

    os.makedirs(args.out_dir, exist_ok=True)
    base = os.path.splitext(os.path.basename(args.sql))[0]
    counts = Counter()
    for name, _ in ORDER:
        rows = buckets[name]
        if not rows:
            continue
        path = os.path.join(args.out_dir, f"{base}.{name}.sql")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(rows) + "\n")
        counts[name] = len(rows)
        print(f"{name:12s} {len(rows):>6} 条  {os.path.getsize(path)/1048576:6.1f} MB  -> {path}")
    print("合计 %d 条" % sum(counts.values()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
