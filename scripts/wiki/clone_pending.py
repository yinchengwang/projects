#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""批量完整克隆 catalog 里本地还没有源码的项目。

用法：
    py -3 scripts/wiki/clone_pending.py --list          # 只列不克隆
    py -3 scripts/wiki/clone_pending.py --run           # 实际克隆
    py -3 scripts/wiki/clone_pending.py --run --limit 5 # 只克隆前 5 个（试水）

约定（2026-12-09 用户要求）：
- **完整克隆**（不要 --depth 1）
- 目标：`D:/opensource-repos/<model 扁平化>/<name>`
- 幂等：已有 `.git` 就跳过
- **单仓硬超时**：默认 240 秒/次；超时或失败就记进 failures.json 并继续下一个，
  绝不因为一个大仓卡住整批（第一版就是被 AutoGPT / Haystack 卡死了三次）
- 每个成功Clone后立刻重建 INDEX.yml
- 进度写 `D:/opensource-repos/.clone-progress.json`，失败清单写 `.clone-failures.json`

分析进程读这两个文件即可与 clone 并行工作。
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import repo_index
import wiki_catalog

CATALOG = _HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml"
ROOT = Path(str(repo_index.root()))
PROGRESS = ROOT / ".clone-progress.json"
FAILURES = ROOT / ".clone-failures.json"
LOG = ROOT / ".clone-last.log"

# 已知超大仓（完整历史 >300MB），放到最后；网络不稳时它们最容易失败
DEFER = {
    "autogpt", "cockroachdb", "tidb", "yugabytedb", "mongodb",
    "arrow", "velox", "iceberg", "hudi", "delta-lake",
    "haystack-ai", "cassandra", "tikv",
}


def pending(defer: bool = True):
    entries = wiki_catalog.parse_catalog(CATALOG.read_text(encoding="utf-8"))
    wiki = {p.name for p in (_HERE.parent.parent / "docs" / "wiki" / "projects").iterdir()
            if p.is_dir()}
    items = [e for e in entries
             if e["name"] not in wiki and not repo_index.path_for(e["name"])]
    if defer:
        return ([e for e in items if e["name"] not in DEFER] +
                [e for e in items if e["name"] in DEFER])
    return items


def target_for(entry) -> Path:
    folder = (entry.get("model") or "unsorted").replace("/", "-")
    return ROOT / folder / entry["name"]


def _dump(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def write_progress(done, total, current, ok, fail):
    _dump(PROGRESS, {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "total": total, "done": done, "current": current,
        "ok": ok, "fail": fail,
    })


def load_failures() -> list:
    if FAILURES.is_file():
        try:
            return json.loads(FAILURES.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return []
    return []


def clone_one(entry, retries: int, timeout: int) -> tuple[bool, str]:
    """返回 (成功?, 失败原因)。绝不抛异常、绝不无限等待。"""
    url, name = entry.get("repo"), entry["name"]
    dst = target_for(entry)
    if not url:
        return False, "no repo field"
    if (dst / ".git").is_dir():
        return True, ""

    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["git", "-c", "http.lowSpeedLimit=1000", "-c", "http.lowSpeedTime=60",
           "clone", "--quiet", url, str(dst)]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    last = ""
    proc = None

    def kill_tree():
        """timeout 只杀 git 主进程，remote-https / index-pack 是它的子进程，
        会继续写目录，导致下次 clone 报「destination ... already exists」。
        必须按进程树整体杀。

        不依赖 psutil（本机没装）：Windows 用 `taskkill /T /F /PID`，
        其他平台用 `os.killpg`。
        """
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15)
            else:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    for i in range(1, retries + 1):
        print("  CLONE [%d/%d] %s (timeout %ds)" % (i, retries, name, timeout), flush=True)
        try:
            with LOG.open("ab") as lf:
                lf.write(("=== %s try %d ===\n" % (name, i)).encode("utf-8"))
                proc = subprocess.Popen(cmd, env=env, stdout=lf,
                                        stderr=subprocess.STDOUT)
                try:
                    rc = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    last = "timeout %ds" % timeout
                    print("  TIMEOUT %s（杀进程树）" % name, flush=True)
                    kill_tree()
                    rc = -1
        except OSError as e:
            last = "spawn error: %s" % e
            rc = -1

        if rc == 0:
            subprocess.run([sys.executable, str(_HERE / "rebuild_repo_index.py")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, ""

        if last != "timeout %ds" % timeout:
            last = "git exit %d" % rc
            print("  FAIL %s: %s" % (name, last), flush=True)

        # 进程树已停，再清残骸（仅限我们刚创建的失败目标，不是用户数据）
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        time.sleep(2)
    return False, last


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=240, help="单次 clone 硬超时（秒）")
    args = ap.parse_args()

    items = pending()
    print("待克隆 %d 个" % len(items), flush=True)
    if args.list or not args.run:
        for i, e in enumerate(items, 1):
            print("%3d. %-28s %-16s %s" % (
                i, e["name"], e.get("model", "?"), e.get("repo", "")))
        return

    if args.limit:
        items = items[:args.limit]
    ok = fail = 0
    failures = load_failures()
    known = {f["name"]: f for f in failures}

    for i, e in enumerate(items, 1):
        if e["name"] in known:
            # 上次失败：清掉残骸后再重试（可能是网络瞬时故障）。
            # agentscope 那次就是「第一次网络断留下半截 .git，第二次 git 说目录非空」。
            stale = target_for(e)
            if stale.exists():
                shutil.rmtree(stale, ignore_errors=True)
            failures[:] = [f for f in failures if f["name"] != e["name"]]
            _dump(FAILURES, failures)
            print("\n[%d/%d] %s  清理残骸后重试（上次: %s）" %
                  (i, len(items), e["name"], known[e["name"]]["reason"]), flush=True)
        print("\n[%d/%d] %s" % (i, len(items), e["name"]), flush=True)
        good, why = clone_one(e, args.retries, args.timeout)
        if good:
            ok += 1
        else:
            fail += 1
            failures.append({"name": e["name"], "reason": why,
                             "at": time.strftime("%Y-%m-%dT%H:%M:%S")})
            _dump(FAILURES, failures)
        write_progress(i, len(items), e["name"], ok, fail)

    print("\n完成：成功 %d / 失败 %d（失败详见 %s）" % (ok, fail, FAILURES), flush=True)


if __name__ == "__main__":
    main()
