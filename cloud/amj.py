#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""爱美剧（amj90.com）HTML 采集器。

这个站没有苹果 CMS 的 JSON 接口（/api.php/provide/vod/ 全 404），只能抓 HTML：

- 列表：``/vodshow/{type}-----------.html``，一页 36 条 ``article.film-card``；
- 详情：``/voddetail/{id}.html``，里面按 ``a.amj-source-option[data-source-sid]``
  给出线路，按 ``div[data-pk-source-panel={sid}] a.module-play-list-link`` 给出分集；
- 播放：``/vodplay/{id}-{sid}-{nid}.html``，页面里 ``#amj-player-data`` 的 JSON 直接
  带 ``url``（``encrypt=0`` 时就是可播的 m3u8）。

因为播放页每集一个请求（~0.5s），这里**只入库播放页地址**，真正的 m3u8 交给 Worker
的 ``/play`` 惰性解析并缓存（workerd 不会自动解 zstd，Worker 侧用 fzstd）。

产出的行保持苹果 CMS 的 ``vod_*`` 形状，这样 ``fetch.normalize`` 可以原样复用。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from typing import Dict, Iterable, List, Optional

import requests
import zstandard

from common import (
    PAGE_SLEEP,
    ROOT,
    SITE_SLEEP,
    TIMEOUT,
    UA,
    day_of,
    log,
    norm_title,
    today,
)

BASE = "https://amj90.com"
SITE_KEY = "amj"

# 站点顶部导航的分类 id（列表页第一段）
TYPES = [
    (1, "电影"),
    (2, "连续剧"),
    (4, "动漫"),
    (3, "综艺"),
    (126, "短剧"),
    (124, "福利"),
]
TYPE_NAMES = {str(t): name for t, name in TYPES}

# 每天每类型抓多少条详情（列表按「最近更新」排序，所以第一页就是最新）。
# 实测（2026-11-25）：站点不发任何 cookie（首页/列表/详情全程 Set-Cookie 为空），
# 所以不存在「靠 cookie 过验证码」这条路；真正的变量是请求速率与累计量 ——
# 0.4s 间隔快速翻列表 + 3s 详情叠加时 ~30 条就撞墙，而 2~3s 间隔连抓 54 条零撞墙。
# 据此把单轮预算放到 12 条/类型（≈72 条/轮），间隔 2.5s；撞墙仍会立刻停并记住进度，
# 增量抓取撞墙即止；全量抓取可设 AMJ_PROXIES 轮换出口 IP 继续。
DETAIL_PER_TYPE = int(os.environ.get("AMJ_DETAIL_PER_TYPE", "12"))
PAGES_PER_TYPE = int(os.environ.get("AMJ_PAGES_PER_TYPE", "2"))

# zstd 解压上限（斗破这种详情页 ~400KB，留足余量）
_MAX_OUTPUT = 16 * 1024 * 1024

_HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "zstd, gzip",
}

CARD_RE = re.compile(r'<article class="film-card">(.*?)</article>', re.S)
ID_RE = re.compile(r'/voddetail/(\d+)\.html')
STATE_RE = re.compile(r'<span class="film-state">([^<]*)</span>')
SCORE_RE = re.compile(r'<span class="film-score">([\d.]+)</span>')
P_RE = re.compile(r'<p>([^<]*)</p>')
IMG_RE = re.compile(r'<img\s+src="([^"]+)"[^>]*alt="([^"]*)"')
TITLE_H3_RE = re.compile(r'<h3><a [^>]*>(.*?)</a></h3>', re.S)
PAGER_RE = re.compile(r'href="(/vodshow/[^"]*?(\d+)---\.html)"')

H1_RE = re.compile(r'<h1[^>]*>(.*?)</h1>', re.S)
PKMETA_RE = re.compile(r'<div class="pk-meta">(.*?)</div>', re.S)
META_A_RE = re.compile(r'<a [^>]*>([^<]*)</a>')
META_SPAN_RE = re.compile(r'<span>([^<]*)</span>')
SYN_RE = re.compile(r'<div class="pk-synopsis">(.*?)</div>', re.S)
DL_RE = re.compile(r'<dt>([^<]*)</dt>\s*<dd>(.*?)</dd>', re.S)
SRC_OPT_RE = re.compile(
    r'<a data-source-sid="(\d+)"\s+data-source-name="([^"]*)"[^>]*>', re.S
)
PANEL_RE = re.compile(
    r'data-pk-source-panel="(\d+)"[^>]*>\s*'
    r'<div class="module-play-list-content pk-episodes">(.*?)</div>',
    re.S,
)
EP_LINK_RE = re.compile(
    r'<a class="module-play-list-link" href="([^"]+)"[^>]*>(.*?)</a>', re.S
)
TAG_RE = re.compile(r"<[^>]+>")

# 站点在请求变多后会甩一个图片验证码墙（<title>访问验证 - 爱美剧</title>，
# 正文里是「完成验证后继续访问」+ .captcha img）。撞到就直接停，别继续硬刷。
BLOCK_MARK = "访问验证"
BLOCK_MARK_ALT = "完成验证后继续访问"

# 详情页很贵（30~400KB），但实测 2~3 秒一条就不会触发验证码墙，取 2.5 秒。
DETAIL_SLEEP = float(os.environ.get("AMJ_DETAIL_SLEEP", "2.5"))


class AmjBlocked(RuntimeError):
    """撞上图片验证码墙，或被 RST 限流（抓太多后站点直接断开 TCP）。"""


_THROTTLE_HINTS = (
    "Connection aborted",
    "ConnectionResetError",
    "RemoteDisconnected",
    "Connection reset by peer",
    "SSLEOFError",
    "UNEXPECTED_EOF",
    "Max retries exceeded",
)


def _looks_like_throttle(exc: BaseException) -> bool:
    """连接被重置/远端直接断开 —— 抓取量过头了，等同撞墙。"""
    text = f"{type(exc).__name__}: {exc}"
    return any(h in text for h in _THROTTLE_HINTS)


# --------------------------------------------------------------------------
# 出口 IP 轮换（只在全量抓取、且用户提供了代理池时启用）
# --------------------------------------------------------------------------
# AMJ_PROXIES: 逗号分隔的代理地址，形态 http://host:port 或
# socks5h://user:pass@host:port；AMJ_ROTATE_ON_BLOCK=1 时撞墙会换一个出口重试，
# 否则保持「撞墙立刻停」的增量语义。
_PROXIES = [p.strip() for p in (os.environ.get("AMJ_PROXIES") or "").split(",") if p.strip()]
_ROTATE_ON_BLOCK = (os.environ.get("AMJ_ROTATE_ON_BLOCK") or "").strip() in {"1", "true", "yes"}
# 撞墙后冷却多少秒再试同一条；0 = 不冷却（默认，配合上层「撞墙即停」）。
_BACKOFF = float(os.environ.get("AMJ_THROTTLE_BACKOFF") or "0")
_proxy_index = 0


def _current_proxy() -> Optional[str]:
    if not _PROXIES:
        return None
    return _PROXIES[_proxy_index % len(_PROXIES)]


def _rotate_proxy(label: str) -> bool:
    """换下一个出口；没有代理池或只有一条时返回 False（表示换不了）。"""
    global _proxy_index
    if len(_PROXIES) < 2:
        return False
    _proxy_index = (_proxy_index + 1) % len(_PROXIES)
    log(f"amj 撞墙，切换出口 -> #{_proxy_index + 1}/{len(_PROXIES)}（{label}）")
    return True


_session = requests.Session()
_session.headers.update(_HEADERS)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def fetch_html(url: str, retries: int = 3) -> str:
    """抓一页 HTML。服务器强制 zstd（不管客户端要什么），这里自己解。"""
    last = None
    attempt = 0
    rotations = 0
    cooled = False
    while True:
        attempt += 1
        proxy = _current_proxy()
        try:
            r = _session.get(
                url,
                timeout=TIMEOUT,
                proxies={"http": proxy, "https": proxy} if proxy else None,
            )
            r.raise_for_status()
            body = r.content
            enc = (r.headers.get("content-encoding") or "").lower()
            if enc == "zstd" or body[:4] == b"\x28\xb5\x2f\xfd":
                body = zstandard.ZstdDecompressor().decompress(
                    body, max_output_size=_MAX_OUTPUT
                )
            text = body.decode("utf-8", "replace")
            if BLOCK_MARK in text and (
                BLOCK_MARK_ALT in text or "captcha" in text
            ):
                raise AmjBlocked(url)
            return text
        except AmjBlocked as exc:
            # 全量抓取可以换出口继续；增量抓取（默认）撞墙即停，留给下一轮。
            # 代理池轮一圈还撞墙就认定是整站限流，别再转。
            if _ROTATE_ON_BLOCK and rotations < len(_PROXIES) and _rotate_proxy(url):
                rotations += 1
                last = exc
                time.sleep(2.0)
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - 网络问题一律重试
            last = exc
            # 抓多了之后站点会直接 RST 掉 TCP（不是回验证码页），效果等同撞墙：
            # 继续硬刷只会把限流窗口拖长，所以单站批量抓取时按 AmjBlocked 处理。
            if _looks_like_throttle(exc) and _ROTATE_ON_BLOCK and _rotate_proxy(url):
                rotations += 1
                time.sleep(2.0)
                continue
            if attempt < retries:
                time.sleep(1.5 * attempt)
                continue
            if _looks_like_throttle(exc):
                # 可选：撞墙后先冷却一段时间再试同一条（AMJ_THROTTLE_BACKOFF 秒，
                # 默认 0 = 不冷却、立刻抛出，交给上层「撞墙即停」处理）。
                if _BACKOFF > 0 and not cooled:
                    cooled = True
                    log(f"amj 被限流（{type(exc).__name__}），冷却 {_BACKOFF:.0f}s 后重试：{url}")
                    time.sleep(_BACKOFF)
                    attempt = 0
                    continue
                raise AmjBlocked(f"{url}: {last}")
            raise RuntimeError(f"fetch failed {url}: {last}")
    raise RuntimeError(f"fetch failed {url}: {last}")


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", TAG_RE.sub("", text or "")).strip()


def _unescape(text: str) -> str:
    return (
        (text or "")
        .replace("&amp;", "&")
        .replace("&quot;", '"')
        .replace("&#39;", "'")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&nbsp;", " ")
    )


# --------------------------------------------------------------------------
# 列表
# --------------------------------------------------------------------------
def list_url(type_id: int, page: int = 1) -> str:
    """列表页地址。``type`` 后面第 8 个空槽是页码（站点自己的分页链接长这样）。"""
    if page <= 1:
        return f"{BASE}/vodshow/{type_id}-----------.html"
    return f"{BASE}/vodshow/{type_id}--------{page}---.html"


def parse_list(html: str) -> List[Dict[str, str]]:
    """列表页 -> [{vod_id, title, poster, remarks, score, year, area}]"""
    out: List[Dict[str, str]] = []
    seen = set()
    for block in CARD_RE.findall(html):
        m = ID_RE.search(block)
        if not m:
            continue
        vid = m.group(1)
        if vid in seen:
            continue
        seen.add(vid)

        title = ""
        tm = TITLE_H3_RE.search(block)
        if tm:
            title = _unescape(_clean(tm.group(1)))
        if not title:
            im = IMG_RE.search(block)
            if im:
                title = _unescape(im.group(2)).replace("海报", "")

        poster = ""
        im = IMG_RE.search(block)
        if im:
            poster = _unescape(im.group(1))

        remarks = ""
        sm = STATE_RE.search(block)
        if sm:
            remarks = _clean(sm.group(1))

        score = ""
        scm = SCORE_RE.search(block)
        if scm:
            score = scm.group(1)

        year, area = "", ""
        pm = P_RE.search(block)
        if pm:
            meta = _clean(pm.group(1))
            parts = [p.strip() for p in meta.split("·")]
            if parts and re.fullmatch(r"(19|20)\d{2}", parts[0] or ""):
                year = parts[0]
                area = " ".join(parts[1:])
            else:
                area = meta

        out.append(
            {
                "vod_id": vid,
                "title": title,
                "poster": poster,
                "remarks": remarks,
                "score": score,
                "year": year,
                "area": area,
            }
        )
    return out


def next_page_url(html: str, current: int) -> Optional[str]:
    """从页脚分页里找下一页（页码 +1 的那个链接）。"""
    want = current + 1
    for href, num in PAGER_RE.findall(html):
        if int(num) == want:
            return BASE + href
    return None


def parse_filters(html: str) -> List[Dict[str, object]]:
    """详情页/列表页的 5 行筛选（剧情/地区/年份/语言/排序），给 App UI 参考。"""
    rows = []
    for row in re.findall(r'<div class="pk-filter-row">(.*?)</div>', html, re.S):
        lm = re.search(r'<span class="pk-filter-label">([^<]*)</span>', row)
        if not lm:
            continue
        options = []
        for cls, href, name in re.findall(
            r'<a class="([^"]*)"\s+href="([^"]*)">([^<]*)</a>', row
        ):
            options.append(
                {
                    "name": _unescape(_clean(name)),
                    "href": _unescape(href),
                    "active": "active" in cls,
                }
            )
        rows.append({"label": _clean(lm.group(1)), "options": options})
    return rows


# --------------------------------------------------------------------------
# 详情
# --------------------------------------------------------------------------
def detail_url(vod_id: str) -> str:
    return f"{BASE}/voddetail/{vod_id}.html"


def play_page_url(vod_id: str, sid: int, nid: int) -> str:
    return f"{BASE}/vodplay/{vod_id}-{sid}-{nid}.html"


def parse_detail(html: str, vod_id: str) -> Dict[str, object]:
    title = ""
    tm = H1_RE.search(html)
    if tm:
        title = _unescape(_clean(tm.group(1)))

    poster = ""
    pm = re.search(r'<img src="([^"]+)" alt="[^"]*海报"', html)
    if pm:
        poster = _unescape(pm.group(1))

    year, area, cls = "", "", ""
    mm = PKMETA_RE.search(html)
    if mm:
        body = mm.group(1)
        ym = META_A_RE.search(body)
        if ym:
            year = _clean(ym.group(1))
        spans = [_clean(s) for s in META_SPAN_RE.findall(body)]
        if spans:
            area = spans[0]
        if len(spans) > 1:
            cls = spans[1]

    synopsis = ""
    sm = SYN_RE.search(html)
    if sm:
        synopsis = _clean(sm.group(1))

    staff: Dict[str, str] = {}
    for key, value in DL_RE.findall(html):
        staff[_clean(key)] = _clean(re.sub(r"&nbsp;", " ", value))
    director = staff.get("导演", "")
    actors = staff.get("主演", "")

    # 线路名：data-source-sid -> name；顺序以页面出现顺序为准
    line_names: List[tuple] = []
    for sid, name in SRC_OPT_RE.findall(html):
        sid_i = int(sid)
        if all(sid_i != s for s, _ in line_names):
            line_names.append((sid_i, _unescape(_clean(name))))

    panels: Dict[int, List[Dict[str, object]]] = {}
    for sid, body in PANEL_RE.findall(html):
        eps = []
        for href, label in EP_LINK_RE.findall(body):
            url = _unescape(href)
            if url.startswith("/"):
                url = BASE + url
            eps.append(
                {
                    "n": len(eps) + 1,
                    "name": _unescape(_clean(label)) or f"第{len(eps) + 1}集",
                    "url": url,
                }
            )
        if eps:
            panels[int(sid)] = eps

    lines = []
    order = [sid for sid, _ in line_names] + [
        sid for sid in panels if sid not in {s for s, _ in line_names}
    ]
    for sid in order:
        eps = panels.get(sid)
        if not eps:
            continue
        name = dict(line_names).get(sid, f"线路{sid}")
        lines.append({"sid": sid, "name": name, "episodes": eps})

    return {
        "vod_id": vod_id,
        "title": title,
        "poster": poster,
        "year": year,
        "area": area,
        "cls": cls,
        "synopsis": synopsis,
        "director": director,
        "actors": actors,
        "lines": lines,
    }


def to_vod(detail: Dict[str, object], fallback_remarks: str = "") -> Dict[str, str]:
    """把详情转成苹果 CMS 的 ``vod_*`` 形状，交给 fetch.normalize 复用。"""
    lines = detail.get("lines") or []
    blocks = []
    for line in lines:
        chunks = []
        for ep in line["episodes"]:
            chunks.append(f"{ep['name']}${ep['url']}")
        if chunks:
            blocks.append("#".join(chunks))
    total = sum(len(line["episodes"]) for line in lines)
    max_eps = max((len(line["episodes"]) for line in lines), default=0)
    remarks = fallback_remarks
    if not remarks:
        remarks = "正片" if max_eps <= 1 else f"更新至{max_eps}集"
    return {
        "vod_id": str(detail["vod_id"]),
        "vod_name": str(detail.get("title") or ""),
        "vod_pic": str(detail.get("poster") or ""),
        "vod_year": str(detail.get("year") or ""),
        "vod_area": str(detail.get("area") or ""),
        "vod_class": str(detail.get("cls") or ""),
        "vod_remarks": remarks,
        "vod_time": today(),
        "vod_douban_id": "",
        "vod_play_url": "$$$".join(blocks),
        "_ep_total": str(total),
    }


# --------------------------------------------------------------------------
# 采集主流程
# --------------------------------------------------------------------------
def state_path() -> str:
    return os.path.join(ROOT, "out", "amj_state.json")


def load_state() -> Dict[str, Dict[str, str]]:
    """{vod_id: {"day": "YYYY-MM-DD", "remarks": "..."}}，用来跳过当天已抓过的。"""
    try:
        with open(state_path(), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except (OSError, ValueError):
        pass
    return {}


def save_state(state: Dict[str, Dict[str, str]]) -> None:
    keep_days = 4
    cutoff = time.time() - keep_days * 86400
    pruned = {}
    for vid, info in state.items():
        try:
            ts = time.mktime(time.strptime(info.get("day", ""), "%Y-%m-%d"))
        except (ValueError, TypeError):
            ts = time.time()
        if ts >= cutoff:
            pruned[vid] = info
    os.makedirs(os.path.dirname(state_path()), exist_ok=True)
    with open(state_path(), "w", encoding="utf-8") as fp:
        json.dump(pruned, fp, ensure_ascii=False, separators=(",", ":"))


def collect_cards(types: Iterable[int], pages: int) -> Dict[str, Dict[str, str]]:
    """按「最近更新」顺序抓每个类型前 pages 页，按出现顺序去重。"""
    cards: Dict[str, Dict[str, str]] = {}
    for type_id in types:
        url = list_url(type_id)
        for page in range(1, max(1, pages) + 1):
            try:
                html = fetch_html(url)
            except AmjBlocked as exc:
                log(f"[amj] 列表撞到验证码墙，停止采集：{exc}")
                return cards
            except Exception as exc:  # noqa: BLE001
                log(f"[amj] list {type_id} p{page} 失败：{exc}")
                break
            items = parse_list(html)
            fresh = 0
            for item in items:
                if item["vod_id"] in cards:
                    continue
                item["type"] = str(type_id)
                cards[item["vod_id"]] = item
                fresh += 1
            log(f"[amj] list type={type_id} p{page} 卡片 {len(items)} 新增 {fresh}")
            if fresh == 0:
                break
            nxt = next_page_url(html, page)
            if not nxt:
                break
            url = nxt
            time.sleep(PAGE_SLEEP)
        time.sleep(SITE_SLEEP)
    return cards


def fetch_rows(
    types: Optional[Iterable[int]] = None,
    pages: int = PAGES_PER_TYPE,
    detail_limit: int = DETAIL_PER_TYPE,
    force: bool = False,
) -> List[Dict[str, str]]:
    """抓一轮，返回 ``vod_*`` 形状的行（已按 type 分桶限制详情数量）。"""
    type_list = [t for t, _ in TYPES] if types is None else list(types)
    cards = collect_cards(type_list, pages)
    log(f"[amj] 列表合计 {len(cards)} 条")

    state = load_state()
    per_type: Dict[str, int] = {}
    rows: List[Dict[str, str]] = []
    today_s = today()
    blocked = False

    for vid, card in cards.items():
        t = card.get("type", "")
        used = per_type.get(t, 0)
        if used >= detail_limit:
            continue
        info = state.get(vid) or {}
        if (
            not force
            and info.get("day") == today_s
            and info.get("remarks") == card.get("remarks")
        ):
            continue  # 当天抓过且状态没变
        per_type[t] = used + 1  # 按「尝试次数」计数，失败也占额度，别把预算全烧在坏页上
        try:
            html = fetch_html(detail_url(vid))
        except AmjBlocked as exc:
            log(f"[amj] 撞到验证码墙，停止本轮：{exc}")
            blocked = True
            break
        except Exception as exc:  # noqa: BLE001
            log(f"[amj] detail {vid} 失败：{exc}")
            time.sleep(DETAIL_SLEEP)
            continue
        detail = parse_detail(html, vid)
        if not detail["title"] or not detail["lines"]:
            log(f"[amj] detail {vid} 无标题或无线路，跳过")
            time.sleep(DETAIL_SLEEP)
            continue
        rows.append(to_vod(detail, card.get("remarks", "")))
        rows[-1]["vod_class"] = (
            f"{TYPE_NAMES.get(str(t), '')}，{rows[-1]['vod_class']}".strip("，")
        )
        state[vid] = {"day": today_s, "remarks": card.get("remarks", "")}
        log(
            f"[amj] detail {vid} {detail['title']} "
            f"线路 {len(detail['lines'])} 集 {sum(len(l['episodes']) for l in detail['lines'])}"
        )
        time.sleep(DETAIL_SLEEP)

    if blocked:
        log(f"[amj] 本轮被验证码打断，已保存 {len(rows)} 条；下一轮从这里继续")
    save_state(state)
    return rows


def dump_json(path: str, items: List[Dict[str, str]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(
            {
                "site": SITE_KEY,
                "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "count": len(items),
                "items": items,
            },
            fp,
            ensure_ascii=False,
            separators=(",", ":"),
        )


def main() -> int:
    ap = argparse.ArgumentParser(description="爱美剧 HTML 采集")
    ap.add_argument("--types", default="", help="逗号分隔的类型 id，默认全部")
    ap.add_argument("--pages", type=int, default=PAGES_PER_TYPE)
    ap.add_argument("--limit", type=int, default=DETAIL_PER_TYPE, help="每类型详情上限")
    ap.add_argument("--force", action="store_true", help="忽略当天去重")
    ap.add_argument("--out", default=os.path.join(ROOT, "out", "amj.json"))
    ap.add_argument("--probe", default="", help="只解析这个 vod_id 的详情并打印")
    args = ap.parse_args()

    if args.probe:
        html = fetch_html(detail_url(args.probe))
        detail = parse_detail(html, args.probe)
        vod = to_vod(detail)
        print(
            json.dumps(
                {
                    "title": detail["title"],
                    "year": detail["year"],
                    "area": detail["area"],
                    "cls": detail["cls"],
                    "lines": [
                        {"sid": l["sid"], "name": l["name"], "eps": len(l["episodes"])}
                        for l in detail["lines"]
                    ],
                    "first_ep": detail["lines"][0]["episodes"][0]
                    if detail["lines"]
                    else None,
                    "norm": norm_title(detail["title"]),
                    "vod_possible_bytes": len(vod["vod_play_url"]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    types = [int(t) for t in args.types.split(",") if t.strip()] or None
    rows = fetch_rows(types=types, pages=args.pages, detail_limit=args.limit, force=args.force)
    dump_json(args.out, rows)
    log(f"[amj] 写入 {args.out}：{len(rows)} 条，{day_of('') } 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
