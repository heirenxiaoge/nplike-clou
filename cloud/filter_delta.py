"""从一份全量 upsert SQL 里筛出「相对已灌库版本」的新增行。

用途：hhzy 回补后全量重算会得到 54,404 部 / 34.6 万条语句，免费版 D1 一天只给 10 万行写入。
用已经灌进 D1 的那份 subjects SQL 作为基线，只挑出新的 sid 与 hhzy 的线路，把写入量压到一天以内。

示例：
    python filter_delta.py --base out/split_b/upsert_v3b.subjects.sql \
        --new-dir out/split_e --out-dir out/split_delta --site hhzy
"""

import argparse
import os
import re

SID_RE = re.compile(r"\('([^']+)'")


def sids_in(path):
    """抓所有 VALUES 元组的第一列（subjects.sql 里就是 sid）。"""
    out = set()
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("INSERT INTO subjects"):
                continue
            # 每行一条多值 INSERT，元组之间是 "),("
            for chunk in line.split("),("):
                m = SID_RE.search(chunk)
                if m:
                    out.add(m.group(1))
    return out


def keep_statements(path, keep):
    """按语句首列是否在 keep 里筛选（用于 subjects / tags / lines）。"""
    kept, total = [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            total += 1
            m = SID_RE.search(line)
            if m and m.group(1) in keep:
                kept.append(line)
    return kept, total


def keep_links(path, site):
    """links 只需要这个站的（新片 + 老片新增的线路）。每行一条单行 INSERT。"""
    kept, total = [], 0
    needle = f"'{site}','"
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            total += 1
            if needle in line:
                kept.append(line)
    return kept, total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True, help="已灌库版本的 subjects.sql")
    ap.add_argument("--new-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--site", default="", help="额外把该站的 links 全带上")
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    base = sids_in(args.base)
    new = sids_in(os.path.join(args.new_dir, "upsert_v4.subjects.sql"))
    delta = new - base
    print(f"基线 {len(base)} 部 / 新全量 {len(new)} 部 / 新增 {len(delta)} 部")

    for name, key in (("subjects", "subjects"), ("tags", "tags"), ("lines", "lines")):
        src = os.path.join(args.new_dir, f"upsert_v4.{name}.sql")
        if not os.path.exists(src):
            continue
        kept, total = keep_statements(src, delta)
        dst = os.path.join(args.out_dir, f"delta.{name}.sql")
        with open(dst, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        print(f"{name:9s} 语句 {total} -> 保留 {len(kept)}  -> {dst}")

    if args.site:
        kept, total = keep_links(os.path.join(args.new_dir, "upsert_v4.links.sql"), args.site)
        dst = os.path.join(args.out_dir, "delta.links.sql")
        with open(dst, "w", encoding="utf-8") as f:
            f.write("\n".join(kept) + ("\n" if kept else ""))
        print(f"links    语句 {total} -> 保留 {len(kept)}（{args.site}） -> {dst}")

    for name in ("facets_clear", "facets", "other"):
        src = os.path.join(args.new_dir, f"upsert_v4.{name}.sql")
        if os.path.exists(src):
            dst = os.path.join(args.out_dir, f"delta.{name}.sql")
            with open(src, encoding="utf-8") as f:
                body = f.read()
            with open(dst, "w", encoding="utf-8") as f:
                f.write(body)
            print(f"{name} 原样复制 -> {dst}")


if __name__ == "__main__":
    main()
