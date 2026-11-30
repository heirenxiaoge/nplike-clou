"""对比两份 subjects SQL，只为「已存在的 sid」生成需要修正的 UPDATE。

场景：hhzy 回补后重算了全量（kind/cat/area 都有校正），但免费版 D1 一天只有 10 万行写入，
不可能把 5.4 万行 subjects 全重灌一遍。这里只挑出「kind / cat / area / ep_count 变了」的行。

示例：
    python diff_subjects.py --base out/split_b/upsert_v3b.subjects.sql \
        --new out/split_e/upsert_v4.subjects.sql --out out/split_delta/delta.fixups.sql
"""

import argparse
import re

# 只从每个 VALUES 元组里取前 13 列（sid..ep_count），够用且不依赖 SQL 里的引号细节
FIELDS = ["sid", "douban_id", "title", "title_norm", "year", "area", "kind",
          "cat", "rating", "poster", "remarks", "ep_count"]


def parse_rows(path):
    rows = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.startswith("INSERT INTO subjects"):
                continue
            body = line.split("VALUES (", 1)[1]
            for chunk in body.split("),("):
                vals = re.findall(r"'((?:[^']|'')*)'|(NULL)|(-?\d+(?:\.\d+)?)",
                                  chunk)
                flat = []
                for a, b, c in vals:
                    if a:
                        flat.append(a.replace("''", "'"))
                    elif b:
                        flat.append(None)
                    else:
                        flat.append(c)
                if len(flat) < 12:
                    continue
                sid = flat[0]
                rows[sid] = {
                    "area": flat[5] or "",
                    "kind": flat[6] or "",
                    "cat": flat[7] or "",
                    "ep_count": flat[11] or "0",
                }
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    base = parse_rows(args.base)
    new = parse_rows(args.new)
    print(f"基线 {len(base)} 行 / 新全量 {len(new)} 行")

    changed = []
    for sid, nv in new.items():
        bv = base.get(sid)
        if not bv:
            continue  # 新增行由 delta.subjects.sql 负责
        patches = {k: nv[k] for k in ("area", "kind", "cat") if nv[k] != bv[k]}
        if str(nv["ep_count"]) != str(bv["ep_count"]):
            patches["ep_count"] = str(int(float(nv["ep_count"])))
        if patches:
            changed.append((sid, patches))

    with open(args.out, "w", encoding="utf-8") as f:
        for sid, patches in changed:
            sets = []
            for k, v in patches.items():
                if k == "ep_count":
                    sets.append(f"ep_count={v}")
                else:
                    sets.append(f"{k}='{v.replace(chr(39), chr(39) * 2)}'")
            f.write(f"UPDATE subjects SET {', '.join(sets)} WHERE sid='{sid}';\n")

    from collections import Counter
    kinds = Counter(tuple(sorted(p)) for _, p in changed)
    print(f"需要修正 {len(changed)} 行 -> {args.out}")
    for k, c in kinds.most_common():
        print("  ", "+".join(k), c)


if __name__ == "__main__":
    main()
