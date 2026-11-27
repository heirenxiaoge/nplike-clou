#!/usr/bin/env python3
"""把 match.py 产出的 upsert*.sql 分批灌进 remote D1，支持断点续跑。

为什么要这个脚本：
- 180 天全量的 SQL 有 300MB+，`wrangler d1 execute --file` 一次灌完要几小时，
  中途断掉（网络抖、电脑睡眠、wrangler 崩）已灌的部分不会回滚，重跑会重复劳动；
- 而且单条 SQL 太大时 wrangler 会报 HTTP 400（D1 单语句上限 ~100KB）。

做法：
- match.py 生成的每条语句都是**单行**（emit_sql 里 chunks 用 "\n".join），
  所以按行切分是安全的，不会被字符串里的分号坑到；
- 按 --chunk-rows 拆成临时文件，逐个 `wrangler d1 execute --remote --file=...`；
- 每批成功就把「已完成行数」写进 out/load_state.json（键 = sql 文件名 + 大小），
  重跑时自动跳过，只补剩下的。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(ROOT, "out", "load_state.json")
TMP_DIR = os.path.join(ROOT, "out", "chunks")
WRANGLER_DIR = os.path.join(ROOT, "worker")


def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def wrangler_cmd() -> list[str]:
    """返回「跑 wrangler」的命令前缀。

    本机（Windows 开发机）用固定路径的 node + worker/node_modules 里的 wrangler.js；
    GitHub Actions 上没有这个目录，退回 `npx --yes wrangler@4`（首次会现下载几分钟）。
    """
    node = os.environ.get("NODE_EXE") or ""
    if not node:
        for cand in (
            r"C:\Users\cnhcl\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\node\bin\node.exe",
            "node",
        ):
            if os.path.exists(cand) or cand == "node":
                node = cand
                break
    wrangler_js = os.path.join(WRANGLER_DIR, "node_modules", "wrangler", "bin", "wrangler.js")
    if node and os.path.exists(wrangler_js):
        return [node, wrangler_js]
    return ["npx", "--yes", "wrangler@4"]


def load_state() -> dict:
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def split_statements(path: str) -> list[str]:
    stmts: list[str] = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n").strip()
            if not line or line.startswith("--"):
                continue
            stmts.append(line)
    return stmts


def run_chunk(cmd_base: list[str], sql_path: str, retries: int = 3) -> bool:
    cmd = cmd_base + ["d1", "execute", "nplike", "--remote", "--yes", "--file=" + sql_path]
    for attempt in range(1, retries + 1):
        proc = subprocess.run(cmd, cwd=WRANGLER_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and '"success": true' in out.replace(" ", " "):
            return True
        if proc.returncode == 0 and "success" in out and "false" not in out:
            return True
        log(f"  批次失败（第 {attempt} 次，exit={proc.returncode}）：{out.strip()[-400:]}")
        if attempt < retries:
            time.sleep(5 * attempt)
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sql", required=True, help="match.py 产出的 upsert*.sql")
    ap.add_argument("--chunk-rows", type=int, default=400, help="每批语句条数（默认 400）")
    ap.add_argument("--max-chunks", type=int, default=0, help="最多灌几批（0=全部，调试用）")
    ap.add_argument("--dry-run", action="store_true", help="只切分不执行")
    args = ap.parse_args()

    if not os.path.exists(args.sql):
        log(f"找不到 SQL：{args.sql}")
        return 1

    size = os.path.getsize(args.sql)
    key = f"{os.path.basename(args.sql)}:{size}"
    state = load_state()
    done_rows = int(state.get(key, {}).get("done_rows") or 0)

    stmts = split_statements(args.sql)
    log(f"{os.path.basename(args.sql)}：{size/1048576:.1f} MB / {len(stmts)} 条语句，已完成 {done_rows} 条")
    if done_rows:
        stmts = stmts[done_rows:]
        log(f"断点续跑：剩余 {len(stmts)} 条")
    if not stmts:
        log("全部已灌完")
        return 0

    cmd_base = wrangler_cmd()
    log("wrangler：" + " ".join(cmd_base))
    os.makedirs(TMP_DIR, exist_ok=True)

    total = len(stmts)
    sent = 0
    chunk_idx = 0
    while stmts:
        chunk_idx += 1
        if args.max_chunks and chunk_idx > args.max_chunks:
            log(f"达到 --max-chunks={args.max_chunks}，先停在这里")
            break
        take, stmts = stmts[: args.chunk_rows], stmts[args.chunk_rows:]
        part = os.path.join(TMP_DIR, f"{os.path.basename(args.sql)}.part{chunk_idx:04d}.sql")
        with open(part, "w", encoding="utf-8") as f:
            f.write("\n".join(take) + "\n")
        if args.dry_run:
            log(f"[dry-run] 批次 {chunk_idx}：{len(take)} 条 -> {part}")
            sent += len(take)
            continue
        log(f"批次 {chunk_idx}：{len(take)} 条（{os.path.getsize(part)/1024:.0f} KB），累计 {done_rows + sent + len(take)}/{done_rows + total}")
        ok = run_chunk(cmd_base, part)
        if not ok:
            log("本批重试耗尽，停下等下次续跑")
            state[key] = {"done_rows": done_rows + sent, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            save_state(state)
            return 1
        sent += len(take)
        state[key] = {"done_rows": done_rows + sent, "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        save_state(state)
        try:
            os.remove(part)
        except OSError:
            pass

    log(f"完成：本次灌 {sent} 条，累计 {done_rows + sent}/{done_rows + total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
