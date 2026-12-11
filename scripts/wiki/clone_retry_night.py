#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""夜间 clone 续跑：把 121 个失败仓重新拉一遍，跑到 2026-12-10 08:00 自动停。

根因诊断（2026-12-10，用同一失败仓 apache/artemis 做对照实验）：

1. **git 的 lowSpeedLimit 是元凶**：大 pack 下载会有 >90s 的低速间隙，git 的
   `curl 28 Operation too slow` 主动 abort —— 网络根本没断，是低速检测自己杀死的。
   lowSpeedLimit=1000/90 → 600s 超时 tmp_pack 0MB；
   lowSpeedLimit=0        → 145s 成功，12651 commit，完整历史。
2. **HTTP/1.1**：HTTP/2 会 stream reset（`curl 92 CANCEL`），必须强制 1.1。
3. **postBuffer 覆盖**：全局被设成 500MB/1GB，实验证明有害，脚本覆盖成 1MB。
4. **临时目录 + 原子改名**：clone 到 `<name>.__cloning__`，成功后 `os.rename()` 到
   最终路径。失败直接删临时目录，最终路径从头到尾没被创建过 —— 彻底解决
   「失败后 .git 残留 → 下次报 directory not empty」。
5. **deadline**：超过 08:00 立刻停；超时兜底用 Python 的 wait(timeout=budget)。

用法：
    py -3 scripts/wiki/clone_retry_night.py --dry-run   # 只列要跑的
    py -3 scripts/wiki/clone_retry_night.py --run       # 后台跑
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import repo_index
import wiki_catalog

ROOT = Path(str(repo_index.root()))
FAILURES = ROOT / ".clone-failures.json"
PROGRESS = ROOT / ".clone-night-progress.json"
LOG = ROOT / ".clone-night.log"
DEADLINE = datetime(2026, 12, 10, 8, 0, 0)

# 已知超大仓（完整历史 >500MB），HTTP/1.1 也可能超时，放最后
DEFER = {
    "mongodb", "cockroachdb", "tidb", "yugabytedb", "autogpt",
    "arrow", "velox", "iceberg", "hudi", "delta-lake", "cassandra",
    "haystack-ai", "tikv", "transformers", "mlx", "localai",
    "qdrant", "milvus", "elasticsearch", "clickhouse",
}


def _dump(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def targets():
    """失败清单里的项目，按「小仓优先、超大仓最后」排序。"""
    if not FAILURES.is_file():
        return []
    fails = json.loads(FAILURES.read_text(encoding="utf-8"))
    names = [f["name"] for f in fails]
    # 读 catalog 拿 tier，T1 优先
    entries = wiki_catalog.parse_catalog(
        (_HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml").read_text(encoding="utf-8"))
    tier = {e["name"]: e.get("tier", "T2") for e in entries}

    def key(n):
        big = 1 if n in DEFER else 0
        order = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4, "T5": 5}
        return (big, order.get(tier.get(n, "T2"), 2), n)

    return sorted(names, key=key)


def final_path(entry_or_name) -> Path:
    name = entry_or_name if isinstance(entry_or_name, str) else entry_or_name["name"]
    entries = wiki_catalog.parse_catalog(
        (_HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml").read_text(encoding="utf-8"))
    e = next((x for x in entries if x["name"] == name), None)
    model = (e or {}).get("model") or "unsorted"
    return ROOT / model.replace("/", "-") / name


def _rmtree(path: Path) -> bool:
    """Windows 上 Git 生成的 .pack/.idx 带只读属性，普通 rmtree 会删不掉。

    onerror 回调先去掉只读位再重试 —— 这是「cannot clean stale final dir」
    连续失败 16 次的真正根因（实测 tmp_pack_* 的 IsReadOnly=True）。
    """
    def onerror(func, target, exc_info):
        try:
            os.chmod(target, 0o777)
            func(target)
        except OSError:
            pass

    if not path.exists():
        return True
    shutil.rmtree(path, onerror=onerror)
    return not path.exists()


def clone_one(name, url, timeout: int) -> tuple[bool, str]:
    """返回 (成功?, 失败原因)。用临时目录 + 原子改名，绝不产生半截最终目录。"""
    import uuid
    final = final_path(name)
    # **临时目录必须唯一**：上一轮超时后孤儿 index-pack 可能仍占着固定的
    # `<name>.__cloning__` 里的 tmp_pack，导致 rmtree 失败、下一轮 clone 报
    # already exists。用 PID+随机数生成唯一名字，每轮都是全新目录，
    # 从根本上避开与残留目录竞争（残留目录单独清理）。
    tmp = final.with_name("%s.__cloning__.%d.%s" % (final.name, os.getpid(), uuid.uuid4().hex[:8]))
    final.parent.mkdir(parents=True, exist_ok=True)

    # 清掉 final 若存在（之前失败留下的半截：有 .git 没工作树）。
    # 只在它确实「不像一个正常仓库」时才删——正常仓库不该被 clone 覆盖。
    if final.exists():
        files = [f for f in final.rglob("*") if f.is_file()]
        if len(files) <= 2 and (final / ".git").exists():
            for attempt in range(1, 6):
                if _rmtree(final):
                    break
                time.sleep(2)
            if final.exists():
                return False, "cannot clean stale final dir (read-only files?)"
        else:
            # 有正常工作树，视为已 clone 成功，直接返回
            return True, "already present"

    # **关键修复（2026-12-10 实验锁定）**：绝不设 git 的 lowSpeedLimit。
    # 大 pack 下载会出现 >90s 的低速间隙，git 的 `curl 28 Operation too slow`
    # 会主动 abort —— 网络根本没断，是低速检测自己杀死了克隆。
    # 对照实验（apache/artemis，GitHub 报 115MB）：
    #   lowSpeedLimit=1000/90  → 600s 超时，tmp_pack 0MB
    #   lowSpeedLimit=0        → 145s 成功，12651 commit，完整历史
    # 超时兜底交给 Python 的 subprocess.wait(timeout=budget)，不用 git 的。
    cmd = [
        "git", "-c", "http.version=HTTP/1.1",
        "-c", "http.lowSpeedLimit=0", "-c", "http.lowSpeedTime=0",
        "-c", "http.postBuffer=1048576", "-c", "https.postBuffer=1048576",
        "clone", "--quiet", url, str(tmp),
    ]
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = None
    reason = ""

    def kill_tree():
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
            else:
                os.killpg(os.getpgid(proc.pid), 9)
        except Exception:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass

    try:
        with LOG.open("ab") as lf:
            lf.write(("\n=== %s @ %s ===\n" % (name, datetime.now().isoformat(timespec="seconds"))).encode("utf-8"))
            proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT)
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                reason = "timeout %ds" % timeout
                kill_tree()
                rc = -1
    except OSError as e:
        reason = "spawn error: %s" % e
        rc = -1

    if rc == 0 and tmp.exists():
        # 成功：原子改名到最终路径。
        # final 若存在，是之前失败留下的半截目录（有 .git 没工作树），必须删干净并复查。
        if final.exists():
            for attempt in range(1, 6):
                shutil.rmtree(final, ignore_errors=True)
                if not final.exists():
                    break
                time.sleep(2)
            if final.exists():
                return False, "cannot clean stale final dir after 5 attempts"
        try:
            tmp.rename(final)
            subprocess.run([sys.executable, str(_HERE / "rebuild_repo_index.py")],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True, ""
        except OSError as e:
            reason = "rename error: %s" % e

    if not reason:
        reason = "git exit %d" % rc

    # 失败：读日志尾行记真实原因，然后删临时目录
    try:
        tail = [l.strip() for l in LOG.read_text(encoding="utf-8", errors="replace").splitlines()
                if l.strip()][-3:]
        detail = " | ".join(tail)
    except OSError:
        detail = ""
    if tmp.exists():
        for attempt in range(1, 6):
            if _rmtree(tmp):
                break
            time.sleep(2)

    return False, reason + (" :: " + detail if detail else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--timeout", type=int, default=600, help="单仓超时秒数，默认 600")
    args = ap.parse_args()

    names = targets()
    print("待续跑 %d 个，deadline %s" % (len(names), DEADLINE), flush=True)
    if args.dry_run or not args.run:
        for i, n in enumerate(names, 1):
            print("%3d. %s" % (i, n))
        return

    entries = wiki_catalog.parse_catalog(
        (_HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml").read_text(encoding="utf-8"))
    url_of = {e["name"]: e.get("repo") for e in entries}

    ok = fail = 0
    failures = json.loads(FAILURES.read_text(encoding="utf-8")) if FAILURES.is_file() else []
    remaining = list(failures)

    for i, name in enumerate(names, 1):
        if datetime.now() >= DEADLINE:
            print("到达 deadline，停止。本轮成功 %d / 失败 %d" % (ok, fail), flush=True)
            break
        url = url_of.get(name)
        if not url:
            continue
        left = (DEADLINE - datetime.now()).total_seconds()
        budget = min(args.timeout, max(60, int(left) - 30))
        print("\n[%d/%d] %s (预算 %ds, 剩 %dm)" % (
            i, len(names), name, budget, int(left // 60)), flush=True)
        good, why = clone_one(name, url, budget)
        if good:
            ok += 1
            remaining = [f for f in remaining if f["name"] != name]
            _dump(FAILURES, remaining)
            print("  OK %s" % name, flush=True)
        else:
            fail += 1
            print("  FAIL %s: %s" % (name, why[:160]), flush=True)
        _dump(PROGRESS, {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "deadline": DEADLINE.isoformat(timespec="seconds"),
            "total": len(names), "done": i, "ok": ok, "fail": fail,
            "remaining_failures": len(remaining),
            "current": name, "reason": why[:200],
        })

    print("\n结束：成功 %d / 失败 %d，剩余失败 %d" % (ok, fail, len(remaining)), flush=True)


if __name__ == "__main__":
    main()
