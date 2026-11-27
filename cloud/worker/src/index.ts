/**
 * NPLike 云端片库 API（Cloudflare Worker + D1）
 *
 * 设计要点：
 *   1. 只读为主：列表 / 详情 / 播放三条 GET。App 不下载任何基础数据。
 *   2. 列表用 keyset 分页（updated_at + sid 游标），不用 OFFSET —— 每页固定读 ~N 行，
 *      D1 免费额度（500 万行读/天）能撑住个人使用。
 *   3. 列表不返回 lines_json，只有详情才返回，单页响应 6~8KB。
 *   4. 分面总数从 facets 表读（每日任务整表重建），不做 COUNT(*)。
 *   5. 全部接口校验 X-App-Key，避免被当成公开接口刷。
 */

export interface Env {
  DB: D1Database;
  APP_KEY?: string;
  MAX_PAGE_SIZE?: string;
}

import { decompress } from "fzstd";

type Row = Record<string, unknown>;

const DEFAULT_PAGE_SIZE = 24;

const json = (data: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(data), {
    ...init,
    headers: {
      "content-type": "application/json; charset=utf-8",
      ...(init.headers || {}),
    },
  });

const bad = (msg: string, code = 400) => json({ error: msg }, { status: code });

/** base64url 编码，Workers 里没有 Buffer */
function b64url(s: string): string {
  return btoa(unescape(encodeURIComponent(s)))
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function unb64url(s: string): string {
  const pad = s.length % 4 === 0 ? "" : "=".repeat(4 - (s.length % 4));
  const raw = atob(s.replace(/-/g, "+").replace(/_/g, "/") + pad);
  return decodeURIComponent(escape(raw));
}

function parseCursor(raw: string | null): { key: string; sid: string } | null {
  if (!raw) return null;
  try {
    const s = unb64url(raw);
    const i = s.lastIndexOf("|");
    if (i <= 0) return null;
    return { key: s.slice(0, i), sid: s.slice(i + 1) };
  } catch {
    return null;
  }
}

function makeCursor(key: string, sid: string): string {
  return b64url(`${key}|${sid}`);
}

/** 组合键必须在 Python 端保持一致：kind=剧集|cat=韩国剧|area=韩国|year=2026 */
function comboKey(kind: string, cat: string, area: string, year: string): string {
  const parts: string[] = [];
  if (kind) parts.push(`kind=${kind}`);
  if (cat) parts.push(`cat=${cat}`);
  if (area) parts.push(`area=${area}`);
  if (year) parts.push(`year=${year}`);
  return parts.length ? parts.join("|") : "all";
}

function authed(req: Request, env: Env): boolean {
  const expect = env.APP_KEY || "";
  if (!expect) return true; // 没配置口令就不校验（本地 wrangler dev 方便）
  const got = req.headers.get("x-app-key") || "";
  return got === expect;
}

// ---------------------------------------------------------------------------
// 列表：GET /api/v1/subjects?kind=&area=&year=&q=&sort=updated|rating&cursor=&size=
// ---------------------------------------------------------------------------
async function listSubjects(req: Request, env: Env): Promise<Response> {
  const url = new URL(req.url);
  const kind = (url.searchParams.get("kind") || "").trim();
  const cat = (url.searchParams.get("cat") || "").trim();
  const area = (url.searchParams.get("area") || "").trim();
  const year = (url.searchParams.get("year") || "").trim();
  const genre = (url.searchParams.get("genre") || "").trim();
  const lang = (url.searchParams.get("lang") || "").trim();
  const q = (url.searchParams.get("q") || "").trim();
  const sort = (url.searchParams.get("sort") || "updated").trim();
  const maxSize = Number(env.MAX_PAGE_SIZE || 48);
  const size = Math.min(Math.max(Number(url.searchParams.get("size") || DEFAULT_PAGE_SIZE), 1), maxSize);
  const cursor = parseCursor(url.searchParams.get("cursor"));

  const where: string[] = ["has_play = 1"];
  const args: unknown[] = [];
  if (kind) {
    where.push("kind = ?");
    args.push(kind);
  }
  if (cat) {
    where.push("cat = ?");
    args.push(cat);
  }
  if (area) {
    where.push("area = ?");
    args.push(area);
  }
  if (year) {
    // 年份既支持精确值（2026），也支持年代桶（2010s/2000s/1990s/1980s/old）
    const bucket = /^(\d{4})s$/.exec(year);
    const from = bucket ? Number(bucket[1]) : NaN;
    if (!Number.isNaN(from)) {
      where.push("year <> '' AND year >= ? AND year < ?");
      args.push(String(from), String(from + 10));
    } else if (year === "old") {
      where.push("year <> '' AND year < '1980'");
    } else {
      where.push("year = ?");
      args.push(year);
    }
  }
  // 题材/语言存在 subject_tags（一片多值），用 IN 子查询做过滤
  if (genre) {
    where.push("sid IN (SELECT sid FROM subject_tags WHERE dim = 'genre' AND val = ?)");
    args.push(genre);
  }
  if (lang) {
    where.push("sid IN (SELECT sid FROM subject_tags WHERE dim = 'lang' AND val = ?)");
    args.push(lang);
  }
  if (q) {
    where.push("title LIKE ?");
    args.push(`%${q}%`);
  }

  // 排序：updated（时间）/ rating（评分）/ hot（人气，用线路集数当代理）
  const numericSort = sort === "rating" || sort === "hot";
  const keyExpr =
    sort === "rating" ? "COALESCE(rating, 0)" : sort === "hot" ? "COALESCE(ep_count, 0)" : "updated_at";
  // 先留一份不含游标的 WHERE，算 total 用
  const baseWhere = where.slice();
  const baseArgs = args.slice();
  if (cursor) {
    where.push(`(${keyExpr} < ? OR (${keyExpr} = ? AND sid < ?))`);
    args.push(numericSort ? Number(cursor.key) : cursor.key, numericSort ? Number(cursor.key) : cursor.key, cursor.sid);
  }

  const sql =
    `SELECT sid, title, year, area, kind, cat, rating, poster, remarks, ep_count, updated_at, has_play ` +
    `FROM subjects WHERE ${where.join(" AND ")} ` +
    `ORDER BY ${keyExpr} DESC, sid DESC LIMIT ?`;
  const rows = await env.DB.prepare(sql)
    .bind(...args, size + 1)
    .all<Row>();

  const list = rows.results || [];
  const hasMore = list.length > size;
  const page = hasMore ? list.slice(0, size) : list;
  const last = page[page.length - 1];
  const nextCursor =
    hasMore && last
      ? makeCursor(
          numericSort
            ? String(sort === "rating" ? (last.rating ?? 0) : (last.ep_count ?? 0))
            : String(last.updated_at),
          String(last.sid)
        )
      : null;

  // 总数直接数同一套 WHERE：分面表只有单维/固定组合的键，
  // 「电影 + 动作」「动作 + 英语」这类交叉条件用分面键会算错（会和列表对不上）
  let total: number | null = null;
  try {
    const row = await env.DB.prepare(`SELECT COUNT(*) AS n FROM subjects WHERE ${baseWhere.join(" AND ")}`)
      .bind(...baseArgs)
      .first<{ n: number }>();
    if (row && row.n != null) total = row.n;
  } catch {
    total = null;
  }

  const body = {
    items: page,
    nextCursor,
    hasMore,
    total,
    sort,
    pageSize: size,
  };

  // 稳定查询走边缘缓存：同一筛选 60 秒内不重复打 D1
  // etag 里带上 total，SQL 行为变化（比如总从 facets 改成 COUNT）时缓存键也跟着变
  const etag = `W/"${size}-${list.length}-${nextCursor ?? ""}-${page.map((r) => r.sid).join(",").length}-${total ?? ""}"`;
  const cache = caches.default;
  const cacheKey = new Request(url.toString(), { method: "GET" });
  if (req.headers.get("if-none-match") === etag) {
    return new Response(null, { status: 304, headers: { etag } });
  }
  const hit = await cache.match(cacheKey);
  if (hit) {
    const clone = new Response(hit.body, hit);
    clone.headers.set("etag", etag);
    clone.headers.set("x-cache", "hit");
    return clone;
  }
  const res = json(body, {
    headers: {
      "cache-control": "public, max-age=60",
      etag,
      "x-cache": "miss",
    },
  });
  await cache.put(cacheKey, res.clone());
  return res;
}

// ---------------------------------------------------------------------------
// 详情：GET /api/v1/subjects/:sid
// ---------------------------------------------------------------------------
type LineMeta = { site?: string; vod_id?: string; ep?: number };
type Ep = { n?: number; name?: string; url?: string };
/** 豆瓣 enrich 的演职人员（`subject_enrich.cast_json` 里存的就是这个数组）。 */
type CastMember = { name: string; role: string };

// 分集明细存在 subject_lines（每 120 集一块），这里按 site 合并回 lines[].eps
async function loadEps(env: Env, sid: string): Promise<Map<string, Ep[]>> {
  const rows = await env.DB.prepare(
    `SELECT site, vod_id, part, eps_json FROM subject_lines
     WHERE sid = ? ORDER BY site, vod_id, part`
  )
    .bind(sid)
    .all<{ site: string; vod_id: string; part: number; eps_json: string }>();
  const out = new Map<string, Ep[]>();
  for (const r of rows.results || []) {
    const key = `${r.site}\u0000${r.vod_id}`;
    let list = out.get(key);
    if (!list) {
      list = [];
      out.set(key, list);
    }
    try {
      const chunk = JSON.parse(String(r.eps_json || "[]")) as Ep[];
      for (const e of chunk) list.push(e);
    } catch {
      // 单块坏了不影响其它块
    }
  }
  return out;
}

async function getSubject(env: Env, sid: string): Promise<Response> {
  const row = await env.DB.prepare(
    `SELECT sid, douban_id, title, title_norm, year, area, kind, cat, rating, poster, remarks,
            ep_count, has_play, updated_at, lines_json, meta_src
     FROM subjects WHERE sid = ?`
  )
    .bind(sid)
    .first<Row>();
  if (!row) return bad("not found", 404);

  // 豆瓣 enrich（简介 / 演职人员）单独一张表，没灌过也不能让详情接口 500
  let summary = "";
  let cast: CastMember[] = [];
  try {
    const e = await env.DB.prepare("SELECT summary, cast_json FROM subject_enrich WHERE sid = ?")
      .bind(sid)
      .first<{ summary: string; cast_json: string }>();
    if (e) {
      summary = String(e.summary || "");
      try {
        const arr = JSON.parse(String(e.cast_json || "[]"));
        if (Array.isArray(arr)) cast = arr as CastMember[];
      } catch {
        cast = [];
      }
    }
  } catch {
    cast = [];
  }

  let metas: LineMeta[] = [];
  try {
    metas = JSON.parse(String(row.lines_json || "[]")) as LineMeta[];
  } catch {
    metas = [];
  }
  const epsByLine = await loadEps(env, sid);
  const lines = metas.map((m) => ({
    site: m.site,
    vod_id: m.vod_id,
    ep: m.ep ?? (epsByLine.get(`${m.site}\u0000${m.vod_id}`)?.length || 0),
    eps: epsByLine.get(`${m.site}\u0000${m.vod_id}`) || [],
  }));

  const { lines_json, ...rest } = row;
  return json(
    { ...rest, summary, cast, lines },
    { headers: { "cache-control": "public, max-age=120" } }
  );
}

// ---------------------------------------------------------------------------
// 播放：GET /api/v1/subjects/:sid/play?site=&ep=  → 302 真实地址
// ---------------------------------------------------------------------------
async function play(env: Env, sid: string, url: URL): Promise<Response> {
  const site = (url.searchParams.get("site") || "").trim();
  const ep = Number(url.searchParams.get("ep") || 0);

  const row = await env.DB.prepare("SELECT lines_json FROM subjects WHERE sid = ?")
    .bind(sid)
    .first<{ lines_json: string }>();
  if (!row) return bad("not found", 404);

  let metas: LineMeta[] = [];
  try {
    metas = JSON.parse(row.lines_json || "[]") as LineMeta[];
  } catch {
    return bad("broken lines", 500);
  }
  if (!metas.length) return bad("no source", 404);

  const line = site ? metas.find((l) => l.site === site) : metas[0];
  if (!line) return bad("no source for site", 404);

  // 只取需要的块：ep 落在 ep_from..ep_to 之间
  const want = ep > 0 ? ep : 1;
  const chunk = await env.DB.prepare(
    `SELECT eps_json FROM subject_lines
     WHERE sid = ? AND site = ? AND vod_id = ? AND ep_from <= ? AND ep_to >= ?
     ORDER BY part LIMIT 1`
  )
    .bind(sid, String(line.site || ""), String(line.vod_id || ""), want, want)
    .first<{ eps_json: string }>();

  let eps: Ep[] = [];
  if (chunk) {
    try {
      eps = JSON.parse(String(chunk.eps_json || "[]")) as Ep[];
    } catch {
      eps = [];
    }
  } else {
    // 集号不一定连续，退化成取该线路第一块
    const first = await env.DB.prepare(
      `SELECT eps_json FROM subject_lines
       WHERE sid = ? AND site = ? AND vod_id = ? ORDER BY part LIMIT 1`
    )
      .bind(sid, String(line.site || ""), String(line.vod_id || ""))
      .first<{ eps_json: string }>();
    try {
      eps = JSON.parse(String(first?.eps_json || "[]")) as Ep[];
    } catch {
      eps = [];
    }
  }
  if (!eps.length) return bad("no source for site", 404);

  const target = ep > 0 ? eps.find((e) => Number(e.n) === ep) : eps[0];
  const playUrl = target?.url || eps[0]?.url || "";
  if (!/^https?:\/\//i.test(playUrl)) return bad("bad url", 500);

  const siteKey = String(line.site || "");
  const epNo = Number(target?.n || 1);

  // 少数站（爱美剧 amj90）的 episode 只给「播放页」地址，真正的 m3u8 要现场解，
  // 解一次写进 play_cache，之后直接命中。
  if (isPageUrl(playUrl)) {
    const real = await resolvePageUrl(env, sid, siteKey, epNo, playUrl);
    if (real) {
      return new Response(null, {
        status: 302,
        headers: {
          location: real,
          "cache-control": "no-store",
          "x-source-site": siteKey,
          "x-episode": String(epNo),
          "x-resolved": "1",
        },
      });
    }
    // amj 有些线路的播放页是加密的（encrypt=4，url 是密文），解不出来就换同站其它线路试试
    const alt = await resolveFromOtherLines(env, sid, metas, line, epNo);
    if (alt) {
      return new Response(null, {
        status: 302,
        headers: {
          location: alt.url,
          "cache-control": "no-store",
          "x-source-site": alt.site,
          "x-episode": String(epNo),
          "x-resolved": "1",
        },
      });
    }
    return bad("page not decodable, switch line", 502);
  }

  // 302 到真实地址：App 端 ExoPlayer 直接跟随，同时这里可做播放统计/签名
  return new Response(null, {
    status: 302,
    headers: {
      location: playUrl,
      "cache-control": "no-store",
      "x-source-site": siteKey,
      "x-episode": String(epNo),
    },
  });
}

// ---------------------------------------------------------------------------
// 播放页 → 真实地址（目前只有 amj90 需要）
// ---------------------------------------------------------------------------
const PAGE_CACHE_TTL = 6 * 3600; // 秒

function isPageUrl(u: string): boolean {
  return /^https?:\/\/[^/]*amj90\.com\/vodplay\//i.test(u);
}

/** 同站的其它线路里找一个能解的（最多试 3 条）。 */
async function resolveFromOtherLines(
  env: Env,
  sid: string,
  metas: LineMeta[],
  current: LineMeta,
  ep: number
): Promise<{ url: string; site: string } | null> {
  const others = metas.filter(
    (m) => String(m.site || "") === "amj" && String(m.vod_id || "") !== String(current.vod_id || "")
  );
  for (const cand of others.slice(0, 3)) {
    const chunk = await env.DB.prepare(
      `SELECT eps_json FROM subject_lines
       WHERE sid = ? AND site = ? AND vod_id = ? AND ep_from <= ? AND ep_to >= ?
       ORDER BY part LIMIT 1`
    )
      .bind(sid, "amj", String(cand.vod_id || ""), ep, ep)
      .first<{ eps_json: string }>();
    let eps: Ep[] = [];
    try {
      eps = JSON.parse(String(chunk?.eps_json || "[]")) as Ep[];
    } catch {
      eps = [];
    }
    const pick = eps.find((e) => Number(e.n) === ep) || eps[0];
    const url = String(pick?.url || "");
    if (!isPageUrl(url)) continue;
    const real = await resolvePageUrl(env, sid, "amj", ep, url);
    if (real) return { url: real, site: "amj" };
  }
  return null;
}

async function resolvePageUrl(
  env: Env,
  sid: string,
  site: string,
  ep: number,
  pageUrl: string
): Promise<string | null> {
  const cached = await env.DB.prepare(
    `SELECT url, updated_at FROM play_cache WHERE sid = ? AND site = ? AND ep = ?`
  )
    .bind(sid, site, ep)
    .first<{ url: string; updated_at: string }>();
  if (cached?.url) {
    const age = (Date.now() - Date.parse(cached.updated_at)) / 1000;
    if (Number.isFinite(age) && age < PAGE_CACHE_TTL) return cached.url;
  }

  const real = await readAmjPlayer(pageUrl);
  if (!real) return null;
  await env.DB.prepare(
    `INSERT INTO play_cache(sid, site, ep, url, updated_at) VALUES (?, ?, ?, ?, ?)
     ON CONFLICT(sid, site, ep) DO UPDATE SET url = excluded.url, updated_at = excluded.updated_at`
  )
    .bind(sid, site, ep, real, new Date().toISOString())
    .run();
  return real;
}

/** 抓播放页并把 #amj-player-data 里的 url 取出来。
 *
 * 站点无视 Accept-Encoding、一律回 zstd，而 workerd 的 fetch 不会解，
 * 所以这里拿原始字节自己用 fzstd 解。
 */
async function readAmjPlayer(
  pageUrl: string,
  diag?: Record<string, unknown>
): Promise<string | null> {
  try {
    const res = await fetch(pageUrl, {
      headers: {
        accept: "text/html,application/xhtml+xml",
        "accept-language": "zh-CN,zh;q=0.9",
        "accept-encoding": "zstd, gzip",
        "user-agent": UA,
      },
    });
    if (diag) diag.status = res.status;
    if (!res.ok) return null;
    const raw = new Uint8Array(await res.arrayBuffer());
    const html = decodeBody(raw, res.headers.get("content-encoding") || "");
    if (diag) {
      diag.bytes = raw.length;
      diag.htmlLen = html ? html.length : -1;
    }
    if (!html) return null;

    const m = html.match(
      /id="amj-player-data"[^>]*>([\s\S]*?)<\/scr[i]pt>/
    );
    if (diag) diag.regexHit = Boolean(m);
    if (!m) return null;
    const data = JSON.parse(m[1].trim()) as { url?: string; encrypt?: number };
    const u = String(data.url || "");
    if (diag) {
      diag.encrypt = data.encrypt;
      diag.urlHead = u.slice(0, 60);
    }
    return /^https?:\/\//i.test(u) ? u : null;
  } catch (e) {
    if (diag) diag.err = String((e as Error)?.message || e);
    return null;
  }
}

const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

function decodeBody(raw: Uint8Array, encoding: string): string | null {
  const enc = encoding.toLowerCase();
  const isZstd =
    enc === "zstd" || (raw[0] === 0x28 && raw[1] === 0xb5 && raw[2] === 0x2f && raw[3] === 0xfd);
  if (isZstd) {
    try {
      return new TextDecoder().decode(decompress(raw));
    } catch {
      return null;
    }
  }
  try {
    return new TextDecoder().decode(raw);
  } catch {
    return null;
  }
}

// ---------------------------------------------------------------------------
// 分面：GET /api/v1/facets
//   → 老的扁平映射 { all: 489, "kind=剧集": 229, "genre=动作": 41, ... }
// 同时给出按维度分好组、按数量倒序的 chips，App 筛选面板直接照着渲染
// （只渲染 total>0 的，所以天然不会出现点了没结果的空 chip）
// ---------------------------------------------------------------------------
// 维度顺序必须与 match.py 生成的 combo_key 段序一致（kind → cat → area → year）。
const FACET_DIMS = ["kind", "cat", "area", "lang", "year"] as const;

async function getFacets(env: Env, url: URL): Promise<Response> {
  // 带 kind / cat 参数时只返回该分类下的子类/地区/语言/年份，
  // 这样点「电影」「动作片」筛选行会跟着变（参考站点的联动效果）
  const kind = (url.searchParams.get("kind") || "").trim();
  const cat = (url.searchParams.get("cat") || "").trim();
  const rows = await env.DB.prepare("SELECT combo_key, total FROM facets").all<{ combo_key: string; total: number }>();
  const map: Record<string, number> = {};
  const buckets: Record<string, { value: string; total: number }[]> = {};
  for (const dim of FACET_DIMS) buckets[dim] = [];
  // 前缀只按「已选维度」拼，且必须按 combo_key 的段序
  const scopes: string[] = [];
  if (kind) scopes.push(`kind=${kind}`);
  if (kind && cat) scopes.push(`cat=${cat}`);
  const prefix = scopes.length ? `${scopes.join("|")}|` : "";
  for (const r of rows.results || []) {
    map[r.combo_key] = r.total;
    let key = r.combo_key;
    if (prefix) {
      if (!key.startsWith(prefix)) continue;
      key = key.slice(prefix.length);
    }
    const eq = key.indexOf("=");
    if (eq <= 0) continue;
    const dim = key.slice(0, eq);
    const value = key.slice(eq + 1);
    // combo_key 里既有单维键（cat=动作片），也有组合键（cat=动作片|year=2026）
    // 组合键拆不出「维度 -> 值」，chip 只用单维键
    if (!value || value.includes("|") || !buckets[dim]) continue;
    buckets[dim].push({ value, total: r.total });
  }
  for (const dim of FACET_DIMS) buckets[dim].sort((a, b) => b.total - a.total || a.value.localeCompare(b.value));
  const allTotal = kind && cat
    ? map[`kind=${kind}|cat=${cat}`] ?? 0
    : kind
      ? map[`kind=${kind}`] ?? 0
      : map.all ?? 0;
  return json(
    { all: allTotal, kind, cat, map, dims: buckets },
    { headers: { "cache-control": "public, max-age=300" } }
  );
}

// ---------------------------------------------------------------------------
// 上报豆瓣元数据：POST /api/v1/report/subjects
// body: [{sid,title,year,area,kind,rating,poster}]
// ---------------------------------------------------------------------------
async function reportSubjects(req: Request, env: Env): Promise<Response> {
  let payload: unknown;
  try {
    payload = await req.json();
  } catch {
    return bad("bad json");
  }
  const list = Array.isArray(payload) ? payload : [];
  if (!list.length) return json({ ok: true, upserted: 0 });

  const now = new Date().toISOString();
  const stmt = env.DB.prepare(
    `INSERT INTO douban_cache(sid, title, year, area, kind, rating, poster, updated_at)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(sid) DO UPDATE SET
       title=excluded.title, year=excluded.year, area=excluded.area, kind=excluded.kind,
       rating=excluded.rating, poster=excluded.poster, updated_at=excluded.updated_at`
  );
  // 评分同时写回 subjects —— 否则 App 读到的 rating 永远是 NULL（douban_cache 只是旁路缓存）
  const rateStmt = env.DB.prepare(
    `UPDATE subjects SET rating = ? WHERE sid = ? AND (rating IS NULL OR rating = 0)`
  );
  const upserts: D1PreparedStatement[] = [];
  const rates: D1PreparedStatement[] = [];
  list.slice(0, 200).forEach((raw) => {
    const r = raw as Row;
    const sid = String(r.sid ?? "");
    const rating = r.rating == null || r.rating === "" ? null : Number(r.rating);
    upserts.push(
      stmt.bind(
        sid,
        String(r.title ?? ""),
        String(r.year ?? ""),
        String(r.area ?? ""),
        String(r.kind ?? ""),
        rating,
        String(r.poster ?? ""),
        now
      )
    );
    if (sid && rating != null && Number.isFinite(rating)) rates.push(rateStmt.bind(rating, sid));
  });
  await env.DB.batch(upserts);
  if (rates.length) await env.DB.batch(rates);
  return json({ ok: true, upserted: upserts.length, rated: rates.length });
}

// ---------------------------------------------------------------------------
// 上报坏链：POST /api/v1/report/dead  body: [{sid, site, vod_id}]
// ---------------------------------------------------------------------------
async function reportDead(req: Request, env: Env): Promise<Response> {
  let payload: unknown;
  try {
    payload = await req.json();
  } catch {
    return bad("bad json");
  }
  const list = Array.isArray(payload) ? payload : [];
  if (!list.length) return json({ ok: true, marked: 0 });

  const now = new Date().toISOString().slice(0, 10);
  const stmt = env.DB.prepare(
    "UPDATE links SET status='dead', last_seen_at=? WHERE sid=? AND site=? AND vod_id=?"
  );
  const batch = list.slice(0, 200).map((raw) => {
    const r = raw as Row;
    return stmt.bind(now, String(r.sid ?? ""), String(r.site ?? ""), String(r.vod_id ?? ""));
  });
  await env.DB.batch(batch);

  // 该片如果没有其它存活线路，就把 has_play 置 0，列表里不再出现
  const sids = Array.from(new Set(list.map((raw) => String((raw as Row).sid ?? "")))).filter(Boolean);
  const fix = env.DB.prepare(
    `UPDATE subjects SET has_play = CASE WHEN EXISTS(
       SELECT 1 FROM links l WHERE l.sid = subjects.sid AND l.status='approved') THEN 1 ELSE 0 END
     WHERE sid = ?`
  );
  await env.DB.batch(sids.map((sid) => fix.bind(sid)));

  return json({ ok: true, marked: batch.length });
}

// ---------------------------------------------------------------------------
export default {
  async fetch(req: Request, env: Env): Promise<Response> {
    const url = new URL(req.url);

    if (req.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "access-control-allow-origin": "*",
          "access-control-allow-headers": "x-app-key, content-type, if-none-match",
          "access-control-allow-methods": "GET, POST, OPTIONS",
        },
      });
    }

    if (url.pathname === "/api/v1/health") {
      return json({ ok: true, ts: Date.now() });
    }

    if (!authed(req, env)) return bad("invalid app key", 401);

    const p = url.pathname;

    try {
      if (req.method === "GET" && p === "/api/v1/subjects") return await listSubjects(req, env);
      if (req.method === "GET" && p === "/api/v1/facets") return await getFacets(env, url);

      const playMatch = p.match(/^\/api\/v1\/subjects\/([^/]+)\/play$/);
      if (req.method === "GET" && playMatch) return await play(env, decodeURIComponent(playMatch[1]), url);

      const detailMatch = p.match(/^\/api\/v1\/subjects\/([^/]+)$/);
      if (req.method === "GET" && detailMatch) return await getSubject(env, decodeURIComponent(detailMatch[1]));

      if (req.method === "POST" && p === "/api/v1/report/subjects") return await reportSubjects(req, env);
      if (req.method === "POST" && p === "/api/v1/report/dead") return await reportDead(req, env);

      return bad("not found", 404);
    } catch (err) {
      return json({ error: String((err as Error)?.message || err) }, { status: 500 });
    }
  },
};

