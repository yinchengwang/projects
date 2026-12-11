#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tarball 兜底：full clone 失败的大仓改用 codeload 单文件下载。

为什么需要它（2026-12-10 实测）：

| 方式 | apache/druid (434MB) | 结果 |
|---|---|---|
| full clone + HTTP/1.1 + lowSpeedLimit=0 | 1061s | early EOF / curl 56 Connection reset |
| git clone --depth 1 | 242s（artemis 115MB）| 成功但 --unshallow 补历史 740s early EOF |
| **codeload tarball** | **198s** | **成功，59.2MB gz → 232MB / 16,818 文件** |

网络环境对 git 的 sideband 长连接极不友好，但对「一个 HTTP GET 下载一个文件」
没问题。tarball 的工作树是完整的（甚至比浅克隆更全），代价只是没有 .git 历史。

对 wiki 的影响：**没有影响**。v2 契约要求的是 `文件#符号`，不是 commit。
拿不到精确字节偏移时按设计文档标为 source-unpinned —— 本脚本会在仓内写
`.wiki-source.json` 记录取源方式与时间。

用法：
    py -3 scripts/wiki/clone_tarball.py --dry-run
    py -3 scripts/wiki/clone_tarball.py --run
    py -3 scripts/wiki/clone_tarball.py --run --limit 5
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import repo_index
import wiki_catalog

ROOT = Path(str(repo_index.root()))
FAILURES = ROOT / ".clone-failures.json"
PROGRESS = ROOT / ".clone-tarball-progress.json"
LOG = ROOT / ".clone-tarball.log"
CATALOG = _HERE.parent.parent / "docs" / "wiki" / "catalog-projects.yml"
MARKER = ".wiki-source.json"

# tarball 也救不了的（体积太离谱或 codeload 也限流），放最后
DEFER = {"mongodb", "cockroachdb", "tidb", "yugabytedb", "arrow", "velox",
         "iceberg", "hudi", "delta-lake", "flink", "materialize", "clickhouse"}


def _dump(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _catalog():
    return wiki_catalog.parse_catalog(CATALOG.read_text(encoding="utf-8"))


def targets():
    """失败清单里的项目，大仓排最后。"""
    if not FAILURES.is_file():
        return []
    fails = json.loads(FAILURES.read_text(encoding="utf-8"))
    names = [f["name"] for f in fails]
    entries = {e["name"]: e for e in _catalog()}
    order = {"T0": 0, "T1": 1, "T2": 2, "T3": 3, "T4": 4, "T5": 5}

    def key(n):
        tier = entries.get(n, {}).get("tier", "T2")
        return (1 if n in DEFER else 0, order.get(tier, 2), n)

    return sorted(names, key=key)


def final_path(name: str) -> Path:
    entries = {e["name"]: e for e in _catalog()}
    model = entries.get(name, {}).get("model") or "unsorted"
    return ROOT / model.replace("/", "-") / name


def _owner_repo(url: str) -> tuple[str, str]:
    u = url.rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    parts = u.split("/")
    return parts[-2], parts[-1]


def _fetch(url: str, dst: Path, timeout: int = 1800) -> tuple[bool, str]:
    """下载单个文件。用 urllib，不经过 git 的 sideband。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "wiki-clone/1.0",
        "Accept": "application/x-gzip",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, dst.open("wb") as f:
            shutil.copyfileobj(r, f, length=1024 * 256)
        return True, ""
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:150])


def _extract(archive: Path, dest: Path) -> tuple[bool, str]:
    """解压并去掉顶层目录。用 Python tarfile（Linux tar.exe 对特殊字符会报错）。"""
    try:
        with tarfile.open(archive, "r:gz") as tf:
            members = tf.getmembers()
            if not members:
                return False, "empty archive"
            # 找到统一顶层目录
            top = members[0].name.split("/")[0]
            for m in members:
                if not m.name.startswith(top + "/") and m.name != top:
                    top = None
                    break
            for m in members:
                if top:
                    rel = m.name[len(top) + 1:] if m.name != top else ""
                    if not rel:
                        continue
                else:
                    rel = m.name
                target = dest / rel
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not m.isfile():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(m)
                if src is None:
                    continue
                with src, target.open("wb") as out:
                    shutil.copyfileobj(src, out, length=1024 * 256)
        return True, ""
    except (tarfile.TarError, OSError) as e:
        return False, "%s: %s" % (type(e).__name__, str(e)[:150])


def _default_branch(owner: str, repo: str, timeout: int = 30) -> str | None:
    """查 GitHub API 拿默认分支。

    **不能假设只有 main / master**：apache/cassandra 的默认分支是 `trunk`，
    apache/hudi 是 `master`，而很多新仓是 `main`。硬编码两个会 404。
    API 挂了就返回 None，让调用方退回 main/master 轮询。
    """
    api = "https://api.github.com/repos/%s/%s" % (owner, repo)
    req = urllib.request.Request(api, headers={
        "User-Agent": "wiki-clone/1.0",
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
        return data.get("default_branch") or None
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return None


def clone_one(name: str, url: str, timeout: int) -> tuple[bool, str]:
    final = final_path(name)
    final.parent.mkdir(parents=True, exist_ok=True)

    if final.exists():
        files = [f for f in final.rglob("*") if f.is_file()]
        if len(files) > 5:
            return True, "already present"
        shutil.rmtree(final, ignore_errors=True)
        if final.exists():
            return False, "cannot clean stale dir"

    owner, repo = _owner_repo(url)
    work = ROOT / ".tarball-work" / name
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    archive = work / "src.tar.gz"

    # 先问 API 默认分支（cassandra 是 trunk，硬编码 main/master 会 404），
    # API 拿不到就退回 main/master 轮询。
    branch = _default_branch(owner, repo)
    candidates = ([branch] if branch else []) + [b for b in ("main", "master") if b != branch]

    last = ""
    ok = False
    for br in candidates:
        tb = "https://codeload.github.com/%s/%s/tar.gz/refs/heads/%s" % (owner, repo, br)
        with LOG.open("ab") as lf:
            lf.write(("\n=== %s %s @ %s ===\n" % (
                name, br, datetime.now().isoformat(timespec="seconds"))).encode("utf-8"))
        got, why = _fetch(tb, archive, timeout=timeout)
        if got and archive.stat().st_size > 1024:
            ok = True
            last = br
            break
        last = "fetch %s failed: %s" % (br, why)
        if archive.exists():
            archive.unlink()

    if not ok:
        shutil.rmtree(work, ignore_errors=True)
        return False, last

    size_mb = archive.stat().st_size / (1024 * 1024)
    with LOG.open("ab") as lf:
        lf.write(("downloaded %.1f MB from branch %s\n" % (size_mb, last)).encode("utf-8"))

    good, why = _extract(archive, final)
    shutil.rmtree(work, ignore_errors=True)
    if not good:
        shutil.rmtree(final, ignore_errors=True)
        return False, "extract: " + why

    # 标记取源方式：无 .git 历史，源码为归档快照
    try:
        (final / MARKER).write_text(json.dumps({
            "fetch_method": "codeload-tarball",
            "branch": last,
            "archive_mb": round(size_mb, 1),
            "fetched_at": datetime.now().isoformat(timespec="seconds"),
            "source_unpinned": True,
            "note": "无 .git 历史；wiki 引用按 文件#符号，不依赖 commit",
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass

    subprocess.run([sys.executable, str(_HERE / "rebuild_repo_index.py")],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True, "%.1f MB @ %s" % (size_mb, last)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()

    names = targets()
    print("待用 tarball 获取 %d 个" % len(names), flush=True)
    if args.dry_run or not args.run:
        for i, n in enumerate(names, 1):
            print("%3d. %s%s" % (i, n, "  (大仓，最后)" if n in DEFER else ""))
        return

    if args.limit:
        names = names[:args.limit]
    entries = {e["name"]: e for e in _catalog()}
    remaining = json.loads(FAILURES.read_text(encoding="utf-8")) if FAILURES.is_file() else []
    ok = fail = 0

    for i, name in enumerate(names, 1):
        url = entries.get(name, {}).get("repo")
        if not url:
            print("\n[%d/%d] %s  SKIP 无 repo 字段" % (i, len(names), name), flush=True)
            continue
        print("\n[%d/%d] %s" % (i, len(names), name), flush=True)
        good, why = clone_one(name, url, args.timeout)
        if good:
            ok += 1
            remaining = [f for f in remaining if f["name"] != name]
            _dump(FAILURES, remaining)
            print("  OK %s  (%s)" % (name, why), flush=True)
        else:
            fail += 1
            print("  FAIL %s: %s" % (name, why[:180]), flush=True)
        _dump(PROGRESS, {
            "updated_at": datetime.now().isoformat(timespec="seconds"),
            "total": len(names), "done": i, "ok": ok, "fail": fail,
            "remaining_failures": len(remaining), "current": name,
            "reason": why[:200],
        })

    print("\n结束：成功 %d / 失败 %d，剩余失败清单 %d" % (ok, fail, len(remaining)), flush=True)


if __name__ == "__main__":
    main()
