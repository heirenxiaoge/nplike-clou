#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线重打标：把已有 raw.json 按新词表（taxonomy v2）重算 分类/子类。

不需要重新抓站：fetch.normalize 已经把源站原分类留在 raw_type/raw_class 里。
产物：
  --out     重打标后的 raw（结构同 raw_180d.json，多 cat、少 genres）
  --report  未覆盖清单 + 每个原始分类的去向（给人看/给用户确认）

用法：
  python retag.py --raw out/raw_180d.json --out out/raw_180d_v2.json --report out/retag_report.txt
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter, defaultdict

import taxonomy

ROOT = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=os.path.join(ROOT, "out", "raw_180d.json"))
    ap.add_argument("--out", default=os.path.join(ROOT, "out", "raw_180d_v2.json"))
    ap.add_argument("--report", default=os.path.join(ROOT, "out", "retag_report.txt"))
    args = ap.parse_args()

    with open(args.raw, "r", encoding="utf-8") as f:
        payload = json.load(f)
    items = payload.get("items") or []

    before = Counter()
    after = Counter()
    dropped = Counter()
    # (site, raw_type) -> {"n": 条数, "kind": 大类, "cat": 子类, "samples": [...]}
    routes: dict[tuple[str, str], dict] = {}
    unknown: dict[str, dict] = {}

    out_items = []
    for row in items:
        before[row.get("kind") or "(空)"] += 1
        tname = (row.get("raw_type") or "").strip()
        kc = taxonomy.class_of(
            tname, row.get("raw_class") or "", row.get("area") or "", int(row.get("ep_count") or 0)
        )
        if kc is None:
            dropped[row.get("site") or "?"] += 1
            continue
        kind, cat = kc
        after[kind or "(空)"] += 1
        key = (row.get("site") or "?", tname)
        slot = routes.setdefault(key, {"n": 0, "kind": kind, "cat": cat, "samples": []})
        slot["n"] += 1
        if len(slot["samples"]) < 3:
            slot["samples"].append(row.get("title") or "")

        for tok in taxonomy.unknown_class(tname, row.get("raw_class") or ""):
            u = unknown.setdefault(tok, {"hits": 0, "samples": [], "sites": set()})
            u["hits"] += 1
            u["sites"].add(row.get("site") or "?")
            if len(u["samples"]) < 4:
                u["samples"].append(row.get("title") or "")

        new_row = {k: v for k, v in row.items() if k not in ("genres",)}
        new_row["kind"] = kind
        new_row["cat"] = cat
        out_items.append(new_row)

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(
            {
                "generated_at": payload.get("generated_at"),
                "window_hours": payload.get("window_hours"),
                "items": out_items,
            },
            f,
            ensure_ascii=False,
        )

    lines: list[str] = []
    lines.append(f"输入 {len(items)} 条，保留 {len(out_items)} 条，丢弃（资讯类）{sum(dropped.values())} 条")
    if dropped:
        lines.append("丢弃明细：" + "，".join(f"{k}={v}" for k, v in dropped.most_common()))
    lines.append("")
    lines.append("== 大类分布（重打标后） ==")
    for k, n in after.most_common():
        lines.append(f"  {k}: {n}")
    lines.append("")
    lines.append("== 每个原始分类的去向（按条数倒序） ==")
    for (site, tname), slot in sorted(routes.items(), key=lambda kv: -kv[1]["n"]):
        cat = slot["cat"] or "—"
        exact = "精确" if tname in taxonomy.SRC_CLASS else "兜底"
        lines.append(
            f"  {slot['n']:>6}  {site:<8} {tname or '(空)':<12} -> {slot['kind']}/{cat}  [{exact}]  "
            + "、".join(s for s in slot["samples"] if s)
        )
    lines.append("")
    lines.append("== 未覆盖的原始分类词 ==")
    if not unknown:
        lines.append("  无")
    for tok, u in sorted(unknown.items(), key=lambda kv: -kv[1]["hits"]):
        lines.append(
            f"  {u['hits']:>6}  {tok:<12} 站点={'/'.join(sorted(u['sites']))}  例："
            + "、".join(s for s in u["samples"] if s)
        )
    lines.append("")
    lines.append("== 兜底猜测过的 type_name（词表里没有，靠规则猜） ==")
    if not taxonomy.GUESSED:
        lines.append("  无")
    for tok, g in sorted(taxonomy.GUESSED.items(), key=lambda kv: -kv[1]["hits"]):
        lines.append(f"  {g['hits']:>6}  {tok} -> {g['kind']}/{g['cat'] or '—'}")

    text = "\n".join(lines)
    with open(args.report, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text)
    print(f"\n写出：{args.out}\n报告：{args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
