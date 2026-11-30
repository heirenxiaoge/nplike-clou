#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""聚合 + 生成 D1 SQL。

输入：out/raw.json（fetch.py 产物，或 seed_from_latest.py 产物）
     data/douban_seed.json（可选：[{sid,title,year,area,kind,rating,poster,title_norm}]）
输出：out/upsert.sql（subjects / links / facets / state 的 upsert 语句）
     out/pending.jsonl（低置信度匹配，留给人工确认）

聚合规则：
  1. 有 vod_douban_id 的直接归到 sid=<douban_id>；
  2. 没有豆瓣 id 的先按 (title_norm, year) 找已有豆瓣主体（含种子），命中就挂成它的线路；
  3. 还找不到就按 (title_norm, year) 跨站聚类，sid 用 `cms:<site>:<vod_id>` 占位；
  4. 同一 sid 的多个线路合并进 lines_json，同站多条只留集数最多的一条。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

from common import dump_json, log, now_iso, today
import taxonomy

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(ROOT, "out")
SEED_FILE = os.path.join(ROOT, "data", "douban_seed.json")

# 每 120 集一段：D1 单条语句 100KB 上限，长剧必须切开
EP_CHUNK = 120

# 备注白名单：只有「更新到第几集/全几集/第几期/完结」这类才是更新说明，
# 源站塞进 vod_remarks 的「国语」「HD中字」「抢先版」一律丢掉
_REMARK_EP = re.compile(
    r"(更新至?\s*\d+|更新至?\s*第?\s*\d+|全\s*\d+\s*集|共\s*\d+\s*集|"
    r"\d+\s*集|第\s*\d+\s*[集期话]|\d+\s*期|完结|大结局|连载中|已完结)"
)

_REMARK_NOISE = re.compile(
    r"(HD|hd|Hd|BD|bd|4K|4k|1080P|1080p|720P|720p|高清|超清|蓝光|中字|字幕|"
    r"双字|无字|国语|粤语|英语|日语|韩语|泰语|抢先|枪版|TC|TS)"
)


def clean_remark(text: str) -> str:
    """备注只保留更新说明，其它（国语/HD中字/抢先版…）返回空串。"""
    t = (text or "").strip()
    if not t:
        return ""
    m = _REMARK_EP.search(t)
    if not m:
        return ""
    # 命中之后还可能拖着「国语」「HD」「中字」这类尾巴，一并剪掉
    out = _REMARK_NOISE.sub("", t[m.start():])
    out = out.strip(" ·,，/|-")
    return out if out else ""

# 第 ④ 步：词表没吃下的原始词 -> {(dim, raw): {dim, raw, hits, sample_sid}}
UNMAPPED: dict[tuple[str, str], dict] = {}
# 只有出现这么多次才值得进 taxonomy_new.json
TAX_NEW_MIN_HITS = 3


def combo_key(kind: str = "", area: str = "", year: str = "") -> str:
    """分面 key，Worker 端必须用完全相同的拼法；无条件是 'all'。"""
    parts = []
    if kind:
        parts.append("kind=" + kind)
    if area:
        parts.append("area=" + area)
    if year:
        parts.append("year=" + year)
    return "|".join(parts) if parts else "all"


def load_seed() -> list[dict]:
    if not os.path.exists(SEED_FILE):
        return []
    try:
        with open(SEED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as exc:
        log(f"豆瓣种子读取失败：{exc}")
        return []


def title_key(norm: str, year: str) -> str:
    return f"{norm}|{year or ''}"


def pick(counter: Counter, default: str = "") -> str:
    if not counter:
        return default
    return counter.most_common(1)[0][0]


def _bump(dim: str, tok: str, sid: str) -> None:
    item = UNMAPPED.setdefault((dim, tok), {"dim": dim, "raw": tok, "hits": 0, "sample_sid": sid})
    item["hits"] += 1
    if not item["sample_sid"]:
        item["sample_sid"] = sid


def note_unmapped(row: dict, sid: str) -> None:
    """第 ④ 步：把词表没吃下的原始词累计起来，等人工确认后再补别名。

    分类信息来自 `vod_class` / `type_name`，语言来自 `vod_lang`；
    这些原始字段由 fetch.normalize 以 raw_* 保留下来。
    """
    for tok in taxonomy.unknown_class(row.get("raw_type") or "", row.get("raw_class") or ""):
        _bump("class", tok, sid)
    raw_lang = (row.get("raw_lang") or "").strip()
    if raw_lang and not taxonomy.map_langs(raw_lang):
        for tok in raw_lang.replace("|", ",").replace("、", ",").split(","):
            tok = tok.strip()
            if tok:
                _bump("lang", tok, sid)


def aggregate(raw_items: list[dict], seed: list[dict], seen_at: str = ""):
    """返回 (subjects, links, pending)。"""
    UNMAPPED.clear()
    seed_by_sid: dict[str, dict] = {}
    seed_by_key: dict[str, str] = {}
    for row in seed:
        sid = str(row.get("sid") or "").strip()
        if not sid:
            continue
        seed_by_sid[sid] = row
        norm = row.get("title_norm") or ""
        if norm:
            seed_by_key.setdefault(title_key(norm, str(row.get("year") or "")), sid)

    buckets: dict[str, dict] = {}
    known_keys: dict[str, str] = dict(seed_by_key)
    pending: list[dict] = []

    # 第一轮：带豆瓣 id 的直接占位
    for row in raw_items:
        did = row.get("douban_id") or ""
        if not did:
            continue
        bucket = buckets.setdefault(did, {"sid": did, "rows": [], "hint": ""})
        bucket["rows"].append(row)
        known_keys.setdefault(title_key(row["title_norm"], row["year"]), did)

    # 第二轮：无豆瓣 id 的按标题+年份挂靠；挂不上就跨站聚类
    orphans: dict[str, list[dict]] = defaultdict(list)
    for row in raw_items:
        if row.get("douban_id"):
            continue
        key = title_key(row["title_norm"], row["year"])
        sid = known_keys.get(key)
        if sid:
            buckets.setdefault(sid, {"sid": sid, "rows": [], "hint": ""})["rows"].append(row)
        else:
            orphans[key].append(row)

    for key, rows in orphans.items():
        best = sorted(rows, key=lambda r: (r["ep_count"], r["updated_at"]), reverse=True)[0]
        norm, year = key.split("|", 1)
        # 没有年份、标题又太短，跨站聚类很容易把不同片子并到一起 —— 只进 pending 不上线
        if not year and len(norm) <= 3 and len({r["site"] for r in rows}) > 1:
            for r in rows:
                pending.append({**r, "reason": "ambiguous_without_year"})
            continue
        sid = f"cms:{best['site']}:{best['vod_id']}"
        buckets[sid] = {"sid": sid, "rows": rows, "hint": best["title"]}
        known_keys.setdefault(key, sid)

    subjects: list[dict] = []
    links: list[dict] = []
    line_rows: list[dict] = []
    for sid, bucket in buckets.items():
        rows = bucket["rows"]
        if not rows:
            continue
        for row in rows:
            note_unmapped(row, sid)
        by_site: dict[str, dict] = {}
        for row in rows:
            old = by_site.get(row["site"])
            if old is None or row["ep_count"] > old["ep_count"]:
                by_site[row["site"]] = row

        seed_row = seed_by_sid.get(sid, {})
        titles = Counter(r["title"] for r in rows)
        years = Counter(r["year"] for r in rows if r["year"])
        areas = Counter(r["area"] for r in rows if r["area"])
        kinds = Counter(r["kind"] for r in rows if r["kind"] and r["kind"] != "其他")
        # 子类（动作片/国产剧/古装仙侠…）取多数，但必须与最终 kind 同源，见下面
        # 备注只认「更新说明」：源站常把「国语」「HD中字」「抢先版」写进 vod_remarks，
        # 直接拼到卡片上会变成「更新国语」这种怪值，所以先过一遍白名单
        cleaned = [clean_remark(r.get("remarks") or "") for r in rows]
        remarks = [c for c in cleaned if c]
        posters = [r["poster"] for r in rows if r["poster"]]

        title = seed_row.get("title") or pick(titles, bucket["hint"])
        year = str(seed_row.get("year") or pick(years, ""))
        area = seed_row.get("area") or pick(areas, "")
        kind = seed_row.get("kind") or pick(kinds, "其他")
        # 子类必须和大类同源：不同站会把同一部片子打成不同大类（电影/短剧/动漫），
        # 如果 kind 和 cat 各取各的多数，就会出现「电影 + 现代都市」「剧集 + 港台综艺」
        # 这种混搭（2026-11-29 用户看到的子分类错乱就是它）。
        if seed_row.get("cat"):
            cat = seed_row["cat"]
        else:
            same_kind = Counter(
                r["cat"] for r in rows if r.get("cat") and (r.get("kind") or "") == kind
            )
            cat = pick(same_kind, "")
        # 片子的地区定下来之后再校正一次子类：站点常把「地区」和「分类」写矛盾
        # （例：2010 年大陆年代剧《步步惊心》在最大资源网被归到「泰剧」）。
        cat = taxonomy.harmonize(kind, cat, area)
        # 最后兜一道：子类必须在这个大类的词表里，否则清空（宁缺勿错）。
        # 影视解说/预告片/科普学习 的 CAT 是空的，所以它们永远没有子类。
        if cat and cat not in (taxonomy.CAT.get(kind) or []):
            cat = ""
        # 赛事转播常被站点当成电影/动漫上架（「11月28日 26-27赛季NBA常规赛 A VS B」），
        # 标题是最可靠的信号，聚合时按标题纠回「体育赛事」。
        if taxonomy.looks_like_sport(title):
            kind = "体育赛事"
            cat = taxonomy.sport_cat(title)
        # 备注取最长的：「更新至12集」比「更新至3集」新
        remark = max(remarks, key=len) if remarks else ""

        # 评分：种子（人工整理）优先，其次用源站自带的 vod_douban_score 里最大的那个。
        # 源站经常把同一分数抄来抄去，取 max 比取平均更稳（避免少量 0 分拉低）。
        rating = seed_row.get("rating")
        if rating is None:
            scores: list[float] = []
            for row in rows:
                try:
                    val = float(str(row.get("douban_score") or "").strip())
                except (TypeError, ValueError):
                    continue
                if 0 < val <= 10:
                    scores.append(val)
            if scores:
                rating = round(max(scores), 1)

        # 标签只留 lang：kind/area 在 subjects 表里是单值列，Worker 的筛选直接 `WHERE kind=? / area=?`，
        # 不需要 subject_tags 再存一份多值副本。之前三个维度都写，1.5 万部片子就是 12 万行标签，
        # D1 免费版一天 10 万行的额度光标签就吃光。多值的只有语言（一片可能「国语,粤语」）。
        tag_sets: dict[str, list[str]] = {"lang": []}
        for row in rows:
            tag_sets["lang"].extend(row.get("langs") or [])
        tags: dict[str, list[str]] = {}
        for dim, values in tag_sets.items():
            uniq = [v for v in dict.fromkeys(values) if v and v != "其他"]
            if uniq:
                tags[dim] = uniq
        # 题材（genre）：站点 vod_class 里的词，按大类白名单过滤（电影的子类已经是题材，
        # 所以电影只收「子类没有」的那些；剧集/动漫/综艺全收）。见 taxonomy.genre_tags。
        genre = taxonomy.genre_tags(kind, [r.get("raw_class") or "" for r in rows])
        if genre:
            tags["genre"] = genre

        lines = []
        for site, row in sorted(by_site.items(), key=lambda kv: -kv[1]["ep_count"]):
            eps = row["eps"]
            # subjects.lines_json 只留摘要：整份分集走 subject_lines 分块表，
            # 否则 700 集的动漫会让单条 INSERT 超过 D1 的 100KB 语句上限。
            lines.append({"site": site, "vod_id": row["vod_id"], "ep": len(eps)})
            for part, start in enumerate(range(0, len(eps), EP_CHUNK)):
                chunk = eps[start : start + EP_CHUNK]
                if not chunk:
                    continue
                line_rows.append(
                    {
                        "sid": sid,
                        "site": site,
                        "vod_id": row["vod_id"],
                        "part": part,
                        "ep_from": int(chunk[0]["n"]),
                        "ep_to": int(chunk[-1]["n"]),
                        "eps": [{"n": e["n"], "name": e["name"], "url": e["url"]} for e in chunk],
                    }
                )
            has_id = bool(row.get("douban_id"))
            links.append(
                {
                    "sid": sid,
                    "site": site,
                    "vod_id": row["vod_id"],
                    "match_type": "exact_id" if has_id else ("title_year" if sid in seed_by_sid else "cluster"),
                    "confidence": 1.0 if has_id else (0.9 if sid in seed_by_sid else 0.8),
                    "ep_count": len(eps),
                    # 必须是「这次真的抓到它的时间」，不能再用源站的 updated_at：
                    # 完结剧的 updated_at 可能是几个月前，却刚刚被全量抓过一遍。
                    # 用内容更新时间当存活时间会让 30 天规则把整个 180 天窗口全判死（已踩过）。
                    "last_seen_at": seen_at or row["updated_at"],
                }
            )

        subjects.append(
            {
                "sid": sid,
                "douban_id": sid if sid.isdigit() else "",
                "title": title,
                "title_norm": seed_row.get("title_norm") or rows[0]["title_norm"],
                "year": year,
                "area": area,
                "kind": kind,
                "cat": cat,
                "rating": rating,
                "poster": seed_row.get("poster") or (posters[0] if posters else ""),
                "remarks": remark,
                "ep_count": max(r["ep_count"] for r in rows),
                "updated_at": max(r["updated_at"] for r in rows),
                "lines": lines,
                "tags": tags,
                "meta_src": "douban" if seed_row else "cms",
            }
        )

    subjects.sort(key=lambda s: (s["updated_at"], s["sid"]), reverse=True)
    return subjects, links, pending, line_rows


# --------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------
def sql_str(value) -> str:
    if value is None:
        return "NULL"
    s = str(value).replace("'", "''").replace("\r", " ").replace("\n", " ")
    return "'" + s + "'"


def sql_num(value) -> str:
    if value in (None, ""):
        return "NULL"
    try:
        return str(float(value))
    except (TypeError, ValueError):
        return "NULL"


def emit_sql(
    subjects: list[dict],
    links: list[dict],
    line_rows: list[dict],
    out_path: str,
    stale_days: int = 180,
    purge_stale: bool = False,
    reset_genre_tags: bool = False,
) -> None:
    stamp = now_iso()
    day = today()
    chunks: list[str] = ["-- generated by match.py at " + stamp, "PRAGMA foreign_keys = ON;"]

    for sub in subjects:
        chunks.append(
            "INSERT INTO subjects(sid,douban_id,title,title_norm,year,area,kind,cat,rating,poster,remarks,"
            "ep_count,has_play,updated_at,lines_json,meta_src,created_at) VALUES ("
            + ",".join(
                [
                    sql_str(sub["sid"]),
                    sql_str(sub["douban_id"] or None),
                    sql_str(sub["title"]),
                    sql_str(sub["title_norm"]),
                    sql_str(sub["year"] or None),
                    sql_str(sub["area"] or None),
                    sql_str(sub["kind"] or None),
                    sql_str(sub.get("cat") or None),
                    sql_num(sub["rating"]),
                    sql_str(sub["poster"] or None),
                    sql_str(sub["remarks"] or None),
                    str(int(sub["ep_count"])),
                    "1",
                    sql_str(sub["updated_at"]),
                    sql_str(dump_json(sub["lines"])),
                    sql_str(sub["meta_src"]),
                    sql_str(stamp),
                ]
            )
            + ") ON CONFLICT(sid) DO UPDATE SET "
            "title=excluded.title,title_norm=excluded.title_norm,year=excluded.year,area=excluded.area,"
            "kind=excluded.kind,cat=COALESCE(excluded.cat,subjects.cat),"
            "rating=COALESCE(excluded.rating,subjects.rating),"
            "poster=COALESCE(excluded.poster,subjects.poster),remarks=excluded.remarks,"
            "ep_count=excluded.ep_count,has_play=1,lines_json=excluded.lines_json,"
            "meta_src=excluded.meta_src,"
            # 只有集数变多或线路内容变了才算「今天更新」，否则会天天把全表刷成今天
            "updated_at=CASE WHEN excluded.ep_count > subjects.ep_count "
            "OR excluded.lines_json <> subjects.lines_json "
            "THEN excluded.updated_at ELSE subjects.updated_at END;"
        )

    for ln in links:
        chunks.append(
            "INSERT INTO links(sid,site,vod_id,match_type,confidence,status,ep_count,last_seen_at,created_at) VALUES ("
            + ",".join(
                [
                    sql_str(ln["sid"]),
                    sql_str(ln["site"]),
                    sql_str(ln["vod_id"]),
                    sql_str(ln["match_type"]),
                    sql_num(ln["confidence"]),
                    "'approved'",
                    str(int(ln["ep_count"])),
                    sql_str(ln["last_seen_at"]),
                    sql_str(stamp),
                ]
            )
            + ") ON CONFLICT(sid,site,vod_id) DO UPDATE SET "
            "match_type=excluded.match_type,confidence=excluded.confidence,status='approved',"
            "ep_count=excluded.ep_count,last_seen_at=excluded.last_seen_at;"
        )

    # 分集明细 / 标签：默认只 upsert，不按 sid 清空。
    # 原因：D1 免费版每天只有 10 万行写入额度，`DELETE ... WHERE sid=…` 删掉的每一行也算一次写入，
    # 1.5 万部片子光清理就要再吃掉 8 万行，全量刷新会被硬生生拖成三天。upsert 已经能覆盖
    # 「内容变了重写同一行」的情况，残留只可能出现在「集数变少 / 标签值被删」这类罕见变化上；
    # 真要清理时在额度充裕的某天手动跑 `--purge-stale`（或单独跑一条 DELETE）。
    if purge_stale:
        for sid in {r["sid"] for r in line_rows}:
            chunks.append("DELETE FROM subject_lines WHERE sid=" + sql_str(sid) + ";")
    for row in line_rows:
        chunks.append(
            "INSERT INTO subject_lines(sid,site,vod_id,part,ep_from,ep_to,eps_json) VALUES ("
            + ",".join(
                [
                    sql_str(row["sid"]),
                    sql_str(row["site"]),
                    sql_str(row["vod_id"]),
                    str(int(row["part"])),
                    str(int(row["ep_from"])),
                    str(int(row["ep_to"])),
                    sql_str(dump_json(row["eps"])),
                ]
            )
            + ") ON CONFLICT(sid,site,vod_id,part) DO UPDATE SET "
            "ep_from=excluded.ep_from,ep_to=excluded.ep_to,eps_json=excluded.eps_json;"
        )

    # 标准分类标签：同上，默认只补写（DO NOTHING），不按 sid 清空。
    # 例外：genre 是「按整部片子的题材集合」算的，集合变小（比如换了词表）时旧的
    # 标签没人删就会一直留在库里，所以整维清零只在「跑全量」时做（--reset-genre-tags）。
    # 每日增量只抓 72 小时，如果也清整维，就会把没被这次抓到的几万条题材全删掉
    # —— 2026-11-29 的 CI 就这么把 6,721 条题材打成了 540 条。
    if purge_stale:
        for sid in {s["sid"] for s in subjects}:
            chunks.append("DELETE FROM subject_tags WHERE sid=" + sql_str(sid) + ";")
    if reset_genre_tags and any((s.get("tags") or {}).get("genre") for s in subjects):
        chunks.append("DELETE FROM subject_tags WHERE dim='genre';")
    tag_rows = 0
    for sub in subjects:
        for dim, values in (sub.get("tags") or {}).items():
            for val in values:
                chunks.append(
                    "INSERT INTO subject_tags(sid,dim,val) VALUES ("
                    + ",".join([sql_str(sub["sid"]), sql_str(dim), sql_str(val)])
                    + ") ON CONFLICT(sid,dim,val) DO NOTHING;"
                )
                tag_rows += 1

    # 先落 links 的 stale 与 subjects 的 has_play，再算分面：
    # 否则分面统计的是「刚 upsert 完、has_play 还全是 1」的状态，
    # 和列表（WHERE has_play = 1）看到的数量对不上（福利 8 条 / 实际可播 1 条）。
    #
    # 存活判定必须跟「抓取窗口」一致（默认 180 天，等于 fetch.py --window），
    # 不能用写死的 30 天：last_seen_at 是抓取时间，30 天没跑全量就会把活线路整片判死。
    chunks.append(
        "UPDATE links SET status='stale' WHERE status='approved' AND last_seen_at IS NOT NULL "
        f"AND last_seen_at < date({sql_str(day)}, '-{int(stale_days)} day');"
    )
    # 只改「口径真的变了」的行：`UPDATE subjects SET has_play = CASE …` 会把整张表重写一遍，
    # 而 D1 的行写入额度是按改写行数算的（1.5 万部 = 1.5 万行白花花没了）。两条定向 UPDATE
    # 各自的 WHERE 里带了「值不等于目标」，实际命中的通常只有几百行。
    chunks.append(
        "UPDATE subjects SET has_play = 0 WHERE has_play <> 0 AND NOT EXISTS("
        "SELECT 1 FROM links l WHERE l.sid = subjects.sid AND l.status='approved');"
    )
    chunks.append(
        "UPDATE subjects SET has_play = 1 WHERE has_play <> 1 AND EXISTS("
        "SELECT 1 FROM links l WHERE l.sid = subjects.sid AND l.status='approved');"
    )

    # 分面整表重建：几百行，成本可忽略
    chunks.append("DELETE FROM facets;")
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT 'all', COUNT(*), "
        + sql_str(day)
        + " FROM subjects WHERE has_play=1;"
    )
    # 组合维度走白名单：facets.combo_key 是主键，重复组合会撞键，必须一维一桶地列全。
    # 覆盖 App 筛选栏的联动：分类(kind) → 子类(cat) → 地区/年份，另一个维度 lang 在 subject_tags 里。
    # 注意：key 里用 COALESCE(col,'')，GROUP BY 必须用同一个表达式 —— 否则 NULL 和 '' 会分成两组、
    # 拼出两个相同的 combo_key，撞主键（2026-11-30 实测踩过）。空值维度（没子类/没地区/没年份）直接不产桶。
    for cols in [
        "kind", "cat", "area", "year",
        "kind, cat", "kind, area", "kind, year",
        "kind, cat, area", "kind, cat, year",
    ]:
        names = [c.strip() for c in cols.split(",")]
        key_expr = "||'|'||".join(f"'{c}='||COALESCE({c},'')" for c in names)
        group_expr = ", ".join(f"COALESCE({c},'')" for c in names)
        guard = "".join(f" AND COALESCE({c},'')<>''" for c in names if c != "kind")
        chunks.append(
            "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
            + key_expr
            + ", COUNT(*), "
            + sql_str(day)
            + " FROM subjects WHERE has_play=1"
            + guard
            + " GROUP BY "
            + group_expr
            + ";"
        )
    # 语言走 subject_tags（多值表，subjects 上没有这一列可 GROUP BY）
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
        "'lang='||t.val, COUNT(DISTINCT t.sid), "
        + sql_str(day)
        + " FROM subject_tags t JOIN subjects s ON s.sid=t.sid "
        "WHERE t.dim='lang' AND s.has_play=1 GROUP BY t.val;"
    )

    # 分类联动：每个 kind 下的语言各自成桶，combo_key 形如 "kind=电影|lang=国语"。
    # 子类维度的联动已经在上面用 subjects.cat 的组合算过了，这里只补语言。
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
        "'kind='||s.kind||'|lang='||t.val, COUNT(DISTINCT t.sid), "
        + sql_str(day)
        + " FROM subject_tags t JOIN subjects s ON s.sid=t.sid "
        "WHERE t.dim='lang' AND s.has_play=1 AND s.kind<>'' "
        "GROUP BY s.kind, t.val;"
    )

    # 子类 + 语言：点了「动漫 › 日韩动漫」后语言桶要跟着收窄
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
        "'kind='||s.kind||'|cat='||s.cat||'|lang='||t.val, COUNT(DISTINCT t.sid), "
        + sql_str(day)
        + " FROM subject_tags t JOIN subjects s ON s.sid=t.sid "
        "WHERE t.dim='lang' AND s.has_play=1 AND s.kind<>'' AND s.cat<>'' "
        "GROUP BY s.kind, s.cat, t.val;"
    )

    # 题材（genre）同样走 subject_tags：``genre=真人秀``、``kind=综艺|genre=真人秀``。
    # App 的题材行按当前分类去取（不同大类的题材词不一样，电影只收子类没覆盖的那些）。
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
        "'genre='||t.val, COUNT(DISTINCT t.sid), "
        + sql_str(day)
        + " FROM subject_tags t JOIN subjects s ON s.sid=t.sid "
        "WHERE t.dim='genre' AND s.has_play=1 GROUP BY t.val;"
    )
    chunks.append(
        "INSERT INTO facets(combo_key,total,refreshed_at) SELECT "
        "'kind='||s.kind||'|genre='||t.val, COUNT(DISTINCT t.sid), "
        + sql_str(day)
        + " FROM subject_tags t JOIN subjects s ON s.sid=t.sid "
        "WHERE t.dim='genre' AND s.has_play=1 AND s.kind<>'' "
        "GROUP BY s.kind, t.val;"
    )

    # 第 ④ 步：词表没吃下的原始词，累计进 tax_pending，等人工补别名
    for item in UNMAPPED.values():
        chunks.append(
            "INSERT INTO tax_pending(dim,raw,hits,sample_sid,updated_at) VALUES ("
            + sql_str(item["dim"])
            + ","
            + sql_str(item["raw"])
            + ","
            + str(int(item["hits"]))
            + ","
            + sql_str(item["sample_sid"])
            + ","
            + sql_str(stamp)
            + ") ON CONFLICT(dim,raw) DO UPDATE SET hits = hits + excluded.hits,"
            "updated_at = excluded.updated_at;"
        )

    chunks.append(
        "INSERT INTO state(k,v,updated_at) VALUES ('last_run',"
        + sql_str(stamp)
        + ","
        + sql_str(stamp)
        + ") ON CONFLICT(k) DO UPDATE SET v=excluded.v,updated_at=excluded.updated_at;"
    )

    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(chunks))
    log(f"SQL 已写出：{out_path}（{len(subjects)} subjects / {len(links)} links / {len(chunks)} 条语句）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", default=os.path.join(OUT_DIR, "raw.json"))
    ap.add_argument("--out", default=os.path.join(OUT_DIR, "upsert.sql"))
    ap.add_argument("--pending", default=os.path.join(OUT_DIR, "pending.jsonl"))
    # 存活判定窗口：默认跟随抓取窗口（raw.json 里的 window_hours），兜底 180 天。
    ap.add_argument("--stale-days", type=int, default=0)
    ap.add_argument(
        "--purge-stale",
        action="store_true",
        help="按 sid 清空 subject_lines / subject_tags 再写（干净但费 D1 写入额度，全量刷新时慎用）",
    )
    ap.add_argument(
        "--reset-genre-tags",
        action="store_true",
        help="整维清空 subject_tags 的 genre 再写。只在全量跑（窗口覆盖整个库）时用；"
        "每日增量用了会把没抓到的几万条题材全删掉",
    )
    args = ap.parse_args()

    if not os.path.exists(args.raw):
        log(f"找不到 {args.raw}，先跑 fetch.py 或 seed_from_latest.py")
        return 2

    with open(args.raw, "r", encoding="utf-8") as f:
        payload = json.load(f)
    raw_items = payload.get("items") or []
    log(f"输入 {len(raw_items)} 条线路记录")

    seed = load_seed()
    log(f"豆瓣种子 {len(seed)} 条")

    # 「看到」的时间 = 这次抓取的时间戳；window_hours 决定多老的线路算死。
    seen_at = str(payload.get("generated_at") or now_iso())
    window_hours = payload.get("window_hours") or 0
    try:
        window_days = max(1, int(round(int(window_hours) / 24)))
    except (TypeError, ValueError):
        window_days = 180
    if args.stale_days > 0:
        stale_days = int(args.stale_days)
    elif 0 < window_days <= 3650:
        stale_days = window_days
    else:
        stale_days = 180
    log(f"抓取时间 {seen_at}，线路存活窗口 {stale_days} 天")

    subjects, links, pending, line_rows = aggregate(raw_items, seed, seen_at)
    with_douban = sum(1 for s in subjects if s["douban_id"])
    log(
        f"聚合出 {len(subjects)} 部片子（有豆瓣 id {with_douban} 部），"
        f"pending {len(pending)} 条，分集分块 {len(line_rows)} 行"
    )

    emit_sql(
        subjects,
        links,
        line_rows,
        args.out,
        stale_days=stale_days,
        purge_stale=args.purge_stale,
        reset_genre_tags=args.reset_genre_tags,
    )

    # 第 ④ 步产物：出现次数够多的未命中词，人工确认后再往 taxonomy.py 的 ALIAS_* 里补
    new_terms = sorted(
        (v for v in UNMAPPED.values() if v["hits"] >= TAX_NEW_MIN_HITS),
        key=lambda v: (-v["hits"], v["dim"], v["raw"]),
    )
    tax_path = os.path.join(os.path.dirname(args.out) or ".", "taxonomy_new.json")
    with open(tax_path, "w", encoding="utf-8") as f:
        json.dump(
            [
                {"dim": v["dim"], "raw": v["raw"], "hits": v["hits"], "sample_sid": v["sample_sid"]}
                for v in new_terms
            ],
            f,
            ensure_ascii=False,
            indent=2,
        )
    log(f"未命中词 {len(UNMAPPED)} 个，其中 {len(new_terms)} 个 ≥{TAX_NEW_MIN_HITS} 次 -> {tax_path}")

    if pending:
        os.makedirs(os.path.dirname(args.pending) or ".", exist_ok=True)
        with open(args.pending, "w", encoding="utf-8") as f:
            for row in pending:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
