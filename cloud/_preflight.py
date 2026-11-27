#!/usr/bin/env python3
"""在本地 SQLite 里空跑一遍 upsert_v3 的全部桶，验证 SQL 能在 D1 上跑通。

D1 就是 SQLite，唯一差别是 D1 对单语句 100KB、事务大小有限制。
灌库前一天先本地过一遍，免得早上 08:05 才发现 SQL 语法/约束不对再等 24 小时。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time

NEW = "out/split/upsert_v3.%s.sql"
# 顺序必须与 HANDOFF §5-0 的灌库顺序一致（facets 依赖 links 灌完后的 has_play）
ORDER = ["subjects", "tags", "links", "other", "facets_clear", "facets", "lines"]


def main() -> int:
    base = os.path.dirname(os.path.abspath(__file__))
    db = os.path.join(base, "out", "_preflight.db")
    if os.path.exists(db):
        os.remove(db)
    con = sqlite3.connect(db)
    con.executescript(open(os.path.join(base, "schema.sql"), encoding="utf-8").read())

    for name in ORDER:
        path = os.path.join(base, NEW % name)
        sql = open(path, encoding="utf-8").read()
        t0 = time.time()
        try:
            con.executescript(sql)
        except sqlite3.Error as exc:
            print(f"FAIL {name}: {exc}")
            return 1
        print(f"{name:<13s} ok  {time.time() - t0:6.1f}s  ({len(sql) / 1048576:.1f} MB)")
    con.commit()

    for table in ("subjects", "links", "subject_lines", "subject_tags", "facets"):
        n = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"{table:<14s} {n}")
    playable = con.execute("SELECT COUNT(*) FROM subjects WHERE has_play=1").fetchone()[0]
    print(f"has_play=1     {playable}")
    rows = con.execute(
        "SELECT combo_key, total FROM facets WHERE combo_key LIKE 'kind=电影%' ORDER BY total DESC LIMIT 8"
    ).fetchall()
    print("facets(kind=电影):", rows)
    langs = con.execute("SELECT COUNT(DISTINCT val) FROM subject_tags WHERE dim='lang'").fetchone()[0]
    print("语言种类:", langs)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
