#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""完整克隆（带 .git 历史）—— 分阶段降载，但绝不牺牲历史。

用户明确要求：**必须有 .git 历史**，不接受 tarball 快照。
所以本脚本只在「传输量」上做妥协，绝不在「历史完整性」上妥协。

三个阶段的降载手段（按代价从小到大）：

1. `--filter=blob:none`（partial clone）
   历史树与 commit 全保留，只是 blob 按需拉取。`git log` / `git blame` 都能用，
   首次看某个文件内容时会自动向远端取。**历史完整**。

2. `--single-branch`
   只拉默认分支的历史，不拉所有 tag 和分支。主干历史完整。
   代价：看不到其他分支的 commit。对 wiki 盘点无影响。

3. `--shallow-since=<date>`（慎用）
   可以砍掉很久以前的历史，但**这会真正丢历史**，所以默认关闭，
   只有用户显式 `--allow-shallow` 才启用。

2026-12-10 实测数据（apache/druid 434MB）：

| 方式 | 耗时 | 结果 |
|---|---|---|
| full clone + HTTP/1.1 + lowSpeedLimit=0 | 1061s | early EOF |
| --filter=blob:none | 待测 | |
| codeload tarball（已否决） | 198s | 成功但无 .git |

网络对 git sideband 长连接极敏感，但把「一次传输的字节数」降下来后成功率显著提高。

用法：
    py -3 scripts/wiki/clone_full.py --dry-run
    py -3 scripts/wiki/clone_full.py --run
    py -3 scripts/wiki/clone_full.py --run --stage 1
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import repo_index
import wiki_catalog

ROOT = Path(str(repo_index.root()))
FAILURES = ROOT / ".clone-failures.json"
PROGRESS = ROOT / ".clone-full-progress.json"
LOG = ROOT / ".clone-full.log"
CATALOG = _HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml"

# 体积离谱的，放最后（它们即使 partial clone 也慢）
DEFER = {"mongodb", "cockroachdb", "tidb", "yugabytedb", "arrow", "velox",
         "iceberg", "hudi", "delta-lake", "flink", "materialize", "cassandra",
         "clickhouse", "trino", "starrocks"}

# 三阶段降载参数。都保留 .git 历史（stage 3 除外，默认不启用）
STAGES = {
    1: {"name": "partial(blob:none)", "args": ["--filter=blob:none"]},
    2: {"name": "partial+single-branch", "args": ["--filter=blob:none", "--single-branch"]},
    3: {"name": "shallow-since(丢历史)", "args": ["--shallow-since=2024-01-01"]},
}


def _dump(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _rmtree(path: Path) -> bool:
    """Windows 上 Git 的 .pack/.idx 带只读属性，普通 rmtree 删不掉。"""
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


def _catalog():
    return wiki_catalog.parse_catalog(CATALOG.read_text(encoding="utf-8"))


def targets():
    if not FAILURES.is_file():
        return []
    fails = json.loads(FAILURES.read_text(encoding="utf-8"))
    entries = {e["name"]: e for e in _catalog()}
    order = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4, "T5": 5}

    def key(n):
        tier = entries.get(n, {}).get("tier", "T2")
        return (1 if n in DEFER else 0, order.get(tier, 2), n)

    return sorted({f["name"] for f in fails}, key=key)


def final_path(name: str) -> Path:
    entries = {e["name"]: e for e in _catalog()}
    model = entries.get(name, {}).get("model") or "unsorted"
    return ROOT / model.replace("/", "-") / name


def clone_one(name: str, url: str, stage: int, timeout: int) -> tuple[bool, str]:
    final = final_path(name)
    tmp = final.with_name("%s.__cloning__.%d.%s" % (
        final.name, os.getpid(), uuid.uuid4().hex[:8]))
    final.parent.mkdir(parents=True, exist_ok=True)

    # final 已存在：正常仓库直接算成功；半截目录清掉
    if final.exists():
        files = [f for f in final.rglob("*") if f.is_file()]
        if len(files) > 5 and (final / ".git").exists():
            return True, "already present (with .git)"
        for _ in range(5):
            if _rmtree(final):
                break
            time.sleep(2)
        if final.exists():
            return False, "cannot clean stale dir"

    stage_args = STAGES[stage]["args"]
    cmd = [
        "git",
        "-c", "http.version=HTTP/1.1",
        "-c", "http.lowSpeedLimit=0", "-c", "http.lowSpeedTime=0",
        "-c", "http.postBuffer=1048576", "-c", "https.postBuffer=1048576",
        "clone", "--quiet", "--progress",
    ] + stage_args + [url, str(tmp)]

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
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15)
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
            lf.write(("\n=== %s stage%d %s @ %s ===\n" % (
                name, stage, STAGES[stage]["name"],
                datetime.now().isoformat(timespec="seconds"))).encode("utf-8"))
            proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT)
            try:
                rc = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                reason = "timeout %ds" % timeout
                kill_tree()
                rc = -1
    except OSError as e:
        return False, "spawn error: %s" % e

    if rc == 0 and tmp.exists():
        # **验收 .git 历史真实存在**：不允许拿快照冒充
        has_git = (tmp / ".git").is_dir()
        commits = 0
        if has_git:
            r = subprocess.run(["git", "-C", str(tmp), "rev-list", "--count", "HEAD"],
                               capture_output=True, text=True, timeout=120)
            commits = int((r.stdout or "0").strip() or 0)
        if not has_git or commits < 1:
            _rmtree(tmp)
            return False, "no git history (has_git=%s commits=%s)" % (has_git, commits)

        if final.exists():
            _rmtree(final)
        try:
            tmp.rename(final)
        except OSError as e:
            _rmtree(tmp)
            return False, "rename error: %s" % e
        subprocess.run([sys.executable, str(_HERE / "rebuild_repo_index.py")],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "stage%d %s, %d commits" % (stage, STAGES[stage]["name"], commits)

    if not reason:
        reason = "git exit %d" % rc
    try:
        tail = [l.strip() for l in LOG.read_text(encoding="utf-8", errors="replace")
                .splitlines() if l.strip()][-2:]
        detail = " | ".join(tail)
    except OSError:
        detail = ""
    _rmtree(tmp)
    return False, reason + (" :: " + detail if detail else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--stage", type=int, default=0, help="只跑某一阶段 1/2/3；0=自动递进")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--allow-shallow", action="store_true",
                    help="允许 stage3（会丢历史，默认禁用）")
    args = ap.parse_args()

    names = targets()
    print("待完整克隆 %d 个（全部要求 .git 历史）" % len(names), flush=True)
    if args.dry_run or not args.run:
        for i, n in enumerate(names, 1):
            print("%3d. %s%s" % (i, n, "  (大仓，最后)" if n in DEFER else ""))
        return

    if args.limit:
        names = names[:args.limit]
    entries = {e["name"]: e for e in _catalog()}
    remaining = json.loads(FAILURES.read_text(encoding="utf-8")) if FAILURES.is_file() else []
    max_stage = 2 if not args.allow_shallow else 3
    ok = fail = 0

    for i, name in enumerate(names, 1):
        url = entries.get(name, {}).get("repo")
        if not url:
            continue
        stages = [args.stage] if args.stage else list(range(1, max_stage + 1))
        good, why = False, ""
        for st in stages:
            print("\n[%d/%d] %s  stage%d %s" % (
                i, len(names), name, st, STAGES[st]["name"]), flush=True)
            good, why = clone_one(name, url, st, args.timeout)
            if good:
                break
            print("  stage%d 失败: %s" % (st, why[:140]), flush=True)
        if good:
            ok += 1
            remaining = [f for f in remaining if f["name"] != name]
            _dump(FAILURES, remaining)
            print("  OK %s  (%s)" % (name, why), flush=True)
        else:
            fail += 1
            print("  FAIL %s（所有阶段都失败）" % name, flush=True)
        _dump(PROGRESS, {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "total": len(names), "done": i, "ok": ok, "fail": fail,
            "remaining_failures": len(remaining), "current": name,
            "reason": why[:200], "stage": args.stage or None,
        })

    print("\n结束：成功 %d / 失败 %d，剩余失败清单 %d" % (ok, fail, len(remaining)), flush=True)


if __name__ == "__main__":
    main()
