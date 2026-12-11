#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""并行分析线程：clone 线程负责拉源码，本线程负责扫行数 + 记档位。

用法：
    py -3 scripts/wiki/analyze_pending.py --once    # 扫一轮就退出
    py -3 scripts/wiki/analyze_pending.py --watch   # 常驻，每 30 秒看一次新仓

与 clone 的协作协议：
- clone 成功一个就重建 INDEX.yml，并写 `.clone-progress.json`
- 本脚本读 INDEX.yml，找「有 .git 但不在 SCALE.yml」的仓，逐个 repo_scale --rebuild --only
- 结果写 `D:/opensource-repos/.analyze-progress.json`

**只做规模盘点，不做特性盘点**——那需要人读源码，不是脚本能替的。
本脚本跑完后，人拿到的是「每个仓多少行、落哪档、目标页数」，
据此按设计文档 §8 第 3 步开始盘特性。
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import repo_index
import repo_scale

ROOT = Path(str(repo_index.root()))
CLONE_PROGRESS = ROOT / ".clone-progress.json"
ANALYZE_PROGRESS = ROOT / ".analyze-progress.json"


def _dump(obj):
    tmp = ANALYZE_PROGRESS.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(ANALYZE_PROGRESS)


def pending_analysis():
    """有 .git、但 SCALE.yml 里没有的仓。"""
    scale = repo_scale.read_scale()
    out = []
    for slug, path in sorted(repo_index.all_repos().items()):
        if slug in scale:
            continue
        if not (path / ".git").is_dir():
            continue
        out.append((slug, path))
    return out


def analyze_once(limit: int = 0, timeout: int = 600) -> dict:
    items = pending_analysis()
    if limit:
        items = items[:limit]
    done = skip = fail = 0
    for slug, _ in items:
        print("SCAN %s" % slug, flush=True)
        try:
            r = subprocess.run(
                [sys.executable, str(_HERE / "repo_scale.py"), "--rebuild", "--only", slug],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", timeout=timeout,
                cwd=str(_HERE),
            )
        except subprocess.TimeoutExpired:
            fail += 1
            print("  TIMEOUT %s" % slug, flush=True)
        else:
            if r.returncode == 0:
                done += 1
                info = repo_scale.info_for(slug) or {}
                print("  OK %s: %s 行 → %s" % (
                    slug, "{:,}".format(info.get("lines", 0)), info.get("tier", "?")), flush=True)
            else:
                fail += 1
                print("  FAIL %s: %s" % (slug, (r.stderr or "").strip()[-200:]), flush=True)
        _dump({
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "scanned": done, "failed": fail, "remaining": len(items) - done - fail,
            "clone_progress": json.loads(CLONE_PROGRESS.read_text(encoding="utf-8"))
            if CLONE_PROGRESS.is_file() else None,
        })
    return {"done": done, "fail": fail}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--interval", type=int, default=30)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    if args.watch:
        print("WATCH 模式：每 %d 秒扫一次新仓" % args.interval, flush=True)
        while True:
            n = len(pending_analysis())
            if n:
                print("\n发现 %d 个待分析的仓" % n, flush=True)
                analyze_once(limit=args.limit)
            time.sleep(args.interval)
    else:
        r = analyze_once(limit=args.limit)
        print("完成：成功 %d / 失败 %d" % (r["done"], r["fail"]), flush=True)


if __name__ == "__main__":
    main()
