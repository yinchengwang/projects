# -*- coding: utf-8 -*-
"""源码规模测量：按行数给每个仓分档。

为什么要有这一层：v2 的分档标尺从「结构性源码文件数」换成「源码行数」，
因为文件数会被作者的拆分习惯扭曲（见计划 §1.1 的 postgres 反例）。
但行数扫描比文件计数慢得多，所以测一次、缓存成 `SCALE.yml`，之后所有规划都读缓存。

用法：
    py -3 repo_scale.py --rebuild               # 全量重扫，写 SCALE.yml
    py -3 repo_scale.py --rebuild --only postgres
    py -3 repo_scale.py --show postgres         # 读缓存打印
    py -3 repo_scale.py --tier postgres         # 只算档位

口径纪律：这份文件里的 `SOURCE_EXTS` 与 `SKIP_DIRS` 是**唯一权威**。
计划文档、分档表、任何规划脚本都必须引用同一份口径，否则总数对不上。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time

import yaml

import repo_index

SCALE_NAME = "SCALE.yml"

# 计入行数的源码扩展名。刻意不含 .md / .txt / .json / .sql：
# SQL 多为测试夹具，文档已在 wiki 里另算。
SOURCE_EXTS = {
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh",
    ".go", ".rs", ".java", ".kt", ".scala",
    ".py", ".ts", ".js", ".mjs", ".rb", ".ex", ".exs", ".ml", ".hs",
    ".cs", ".swift", ".lua",
    ".y", ".l", ".proto",
}

# 整个目录剔除。小写比较，命中任一层即剪掉。
SKIP_DIRS = {
    "test", "tests", "testing", "docs", "doc", "documentation",
    "examples", "example", "cookbook", "vendor", "third_party", "thirdparty",
    "node_modules", ".git", "build", "dist", "out", "target",
    "benchmarks", "benchmark", "bench", "samples", "sample", "tutorial",
    "tutorials", "demo", "demos", "website", "site", "assets",
    "snowball", "timezone", "__pycache__", ".venv", "venv",
}

# 文件名模式剔除：测试文件散在源码目录里的情况（Go / Python / Rust 常见）。
SKIP_FILE_RE = re.compile(
    r"(?i)(_test\.go|_test\.py|^test_.*\.py$|_spec\.rb$|^tests?\.rs$|\.test\.(js|ts)$|\.spec\.(js|ts)$)"
)

# 平台垫片：算源码但不算机制，分档时剔掉可以避免 Windows 垫片把 Linux 项目抬高。
SKIP_PATH_PARTS = {"win32", "win64", "windows", "port"}

_BLOCK = 1 << 20  # 1 MB


def count_lines(path: str) -> int:
    """数文件行数。

    用块读取数 `\\n`，不逐行迭代 —— 逐行对 15 GB 源码要几十分钟，
    块读实测快一个数量级。

    **末行判定不能二次开文件**：初版在块读之后又 seek 到末尾读 1 字节，
    这让每个文件都多一次 open/close，在几十万小文件的仓（questdb、
    elasticsearch）上把扫描时间翻倍。改成一趟读完并记住最后一个字节。
    """
    newlines = 0
    last_byte = b"\n"
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(_BLOCK)
                if not chunk:
                    break
                newlines += chunk.count(b"\n")
                last_byte = chunk[-1:]
    except OSError:
        return 0
    if last_byte != b"\n":
        newlines += 1
    return newlines


def scan_repo(repo_root: str) -> dict:
    """扫一个仓，返回 {lines, files, scanned_at}。"""
    lines = 0
    files = 0
    root = os.path.abspath(repo_root)
    for dirpath, dirnames, filenames in os.walk(root):
        # 剪枝：小写命中即跳；子目录名也能对上
        dirnames[:] = [
            d for d in dirnames
            if d.lower() not in SKIP_DIRS and d.lower() not in SKIP_PATH_PARTS
        ]
        for name in filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext not in SOURCE_EXTS:
                continue
            if SKIP_FILE_RE.search(name):
                continue
            n = count_lines(os.path.join(dirpath, name))
            if n:
                lines += n
                files += 1
    return {"lines": lines, "files": files}


# 档位门槛：(下界含, 上界不含, 名称, 页数下限, 页数上限)
TIERS = [
    (0,          30_000,     "T0-微",   20,  30),
    (30_000,     100_000,    "T1-小",   30,  45),
    (100_000,    250_000,    "T2-中",   45,  70),
    (250_000,    600_000,    "T3-大",   70, 110),
    (600_000,    1_200_000,  "T4-巨",  110, 180),
    (1_200_000,  float("inf"), "T5-超巨", 180, 260),
]


def tier_for(lines: int) -> dict:
    """给行数，返回档位信息。0 行（未扫）返回 unknown。"""
    if lines <= 0:
        return {"tier": "unknown", "pages_min": 0, "pages_max": 0}
    for lo, hi, name, pmin, pmax in TIERS:
        if lo <= lines < hi:
            return {"tier": name, "pages_min": pmin, "pages_max": pmax}
    return {"tier": "unknown", "pages_min": 0, "pages_max": 0}


def scale_path() -> str:
    return os.path.join(str(repo_index.root()), SCALE_NAME)


def _slug_for_dirname(dirname: str) -> str:
    """仓库目录名 → wiki slug。

    `repo_index.all_repos()` 的键是**目录名**（`DeepSpeed`、`text-generation-inference`），
    而 wiki 目录用的是 **slug**（`deepspeed`、`tgi`）。SCALE.yml 必须按 slug 存，
    否则按 slug 查会查不到——那 4 个别名的项目会被判成「未扫描」、
    在规划里落进 unknown 档、页数目标变成 0。
    """
    reverse = {v: k for k, v in repo_index.SLUG_ALIASES.items()}
    return reverse.get(dirname, dirname)


def read_scale() -> dict:
    """读 SCALE.yml，返回 {slug: {lines, files, tier, pages_min, pages_max}}。"""
    path = scale_path()
    if not os.path.isfile(path):
        return {}
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    return raw.get("repos", {}) or {}


def info_for(slug: str) -> dict | None:
    """按 wiki slug 取规模信息。

    先按 slug 直查；查不到则把 slug 解析成仓库路径，再用目录名反查一次——
    这样即便 SCALE.yml 是旧版本（按目录名存的），也能取到值。
    """
    data = read_scale()
    if slug in data:
        return data[slug]
    path = repo_index.path_for(slug)
    if not path:
        return None
    dirname = os.path.basename(os.path.normpath(path))
    return data.get(dirname)


def write_scale(data: dict) -> str:
    path = scale_path()
    payload = {
        "root": str(repo_index.root()).replace("\\", "/"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "exts": sorted(SOURCE_EXTS),
        "skip_dirs": sorted(SKIP_DIRS),
        "repos": data,
    }
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        yaml.safe_dump(payload, f, allow_unicode=True, sort_keys=True, default_flow_style=False)
    return path


def rebuild(only: str | None = None) -> dict:
    """重扫并写缓存。only 给定时只重扫那一个仓，其余保留旧值。

    **键统一按 wiki slug 写**，见 `_slug_for_dirname` 的注释。
    """
    data = read_scale()
    if only:
        path = repo_index.path_for(only)
        if not path:
            raise SystemExit("仓不存在：%s" % only)
        targets = [(only, path)]
    else:
        targets = []
        for dirname, path in repo_index.all_repos().items():
            targets.append((_slug_for_dirname(dirname), path))

    for i, (slug, path) in enumerate(sorted(targets), 1):
        info = scan_repo(path)
        t = tier_for(info["lines"])
        data[slug] = {**info, **t}
        sys.stderr.write("[%d/%d] %-28s %10s 行  %s\n" % (
            i, len(targets), slug, "{:,}".format(info["lines"]), t["tier"]))
    write_scale(data)
    return data


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="源码规模测量与分档")
    ap.add_argument("--rebuild", action="store_true", help="重扫并写 SCALE.yml")
    ap.add_argument("--only", help="只重扫一个仓（slug）")
    ap.add_argument("--show", metavar="SLUG", help="打印某仓的规模")
    ap.add_argument("--tier", metavar="SLUG", help="只算档位")
    ap.add_argument("--stats", action="store_true", help="按档位汇总全部仓")
    args = ap.parse_args(argv)

    if args.rebuild:
        data = rebuild(args.only)
        print("已写 %s，共 %d 个仓" % (scale_path(), len(data)))
        return 0

    data = read_scale()
    if args.show:
        info = data.get(args.show)
        if not info:
            print("%s 不在 SCALE.yml 里，先跑 --rebuild --only %s" % (args.show, args.show))
            return 1
        print("%s：%s 行 / %s 个文件 → %s（目标 %d–%d 页）" % (
            args.show, "{:,}".format(info["lines"]), "{:,}".format(info["files"]),
            info["tier"], info["pages_min"], info["pages_max"]))
        return 0

    if args.tier:
        info = data.get(args.tier)
        if not info:
            return 1
        print(info["tier"])
        return 0

    if args.stats:
        buckets = {}
        for slug, info in data.items():
            t = info.get("tier", "unknown")
            buckets.setdefault(t, []).append(info["lines"])
        total = 0
        for lo, hi, name, pmin, pmax in TIERS:
            v = buckets.get(name, [])
            total += len(v)
            if v:
                print("%-8s %3d 个仓，共 %s 行，目标 %d–%d 页/仓 → 合计 %d–%d 页" % (
                    name, len(v), "{:,}".format(sum(v)), pmin, pmax,
                    len(v) * pmin, len(v) * pmax))
        if buckets.get("unknown"):
            print("unknown  %d 个仓（未扫描）" % len(buckets["unknown"]))
        print("合计 %d 个仓" % total)
        return 0

    print("用 --rebuild / --show / --tier / --stats，见 --help")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
