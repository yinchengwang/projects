# -*- coding: utf-8 -*-
"""开源代码仓统一位置解析。

2026-12-08 起源码仓不再放在 `<仓根>/.cache/repos/`，而是集中到仓库外的
统一目录，并按 catalog 的 `model` 分类分子目录：

    D:/opensource-repos/
    ├── INDEX.yml              # 本模块读的唯一索引
    ├── ai-agent/<name>/
    ├── ai-llm/<name>/
    ├── ai-rag/<name>/
    ├── columnar/<name>/
    ├── ...
    └── vector/<name>/

为什么要搬出仓库：15 GB、124 个仓，放在工作树里每次 `git status`、备份、
审计都要扫一遍；而它们本质是可重建的第三方源码，不属于本仓产物。

根目录可由环境变量 `WIKI_REPO_ROOT` 覆盖（CI 与临时测试用）。
本模块不依赖第三方 YAML 库，只解析 INDEX.yml 的受限子集。
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_ROOT = "D:/opensource-repos"
ENV_ROOT = "WIKI_REPO_ROOT"
INDEX_NAME = "INDEX.yml"

# catalog model → 目录名。ai/agent 这类带斜杠的分类会压平成 ai-agent，
# 保证一层目录可读完，不出现两级嵌套。
UNSORTED = "_unsorted"

# wiki slug 与仓库目录名不同形的情况。
#
# 为什么必须显式列出来：`tgi` 的项目仓目录叫 `text-generation-inference`，
# `deepspeed` 的叫 `DeepSpeed`。只靠 repo_index 扫描永远匹配不上，门禁会
# 静默退化成「没有源码、跳过 refs」——这比报错更危险，因为 FAIL 会变成 PASS。
# 新增这类项目时在这里加一行；缺失会被 test_repo_index.py 的门禁测试抓到。
SLUG_ALIASES = {
    "tgi": "text-generation-inference",
    "deepspeed": "DeepSpeed",
    "megatron-lm": "Megatron-LM",
    "transformer-engine": "TransformerEngine",
    "mysql": "mysql-server",
    "sqlite3": "sqlite",
}


def root() -> Path:
    """统一仓根目录。"""
    return Path(os.getenv(ENV_ROOT, DEFAULT_ROOT)).expanduser()


def flat_model(model: str) -> str:
    """`ai/agent` → `ai-agent`。空值落到 _unsorted。"""
    name = (model or "").strip().replace("/", "-")
    return name or UNSORTED


def read_index(root_dir: Path | None = None) -> dict[str, Path]:
    """解析 INDEX.yml，返回 {仓库名: 绝对路径}。

    文件不存在时返回空字典——调用方应回退到 `scan()`，不能因为索引缺失
    就把「有源码」误判成「没源码」。
    """
    base = Path(root_dir) if root_dir else root()
    index = base / INDEX_NAME
    if not index.is_file():
        return {}
    out: dict[str, Path] = {}
    name = None
    rel = None
    for raw in index.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("- name:"):
            if name and rel:
                out[name] = base / rel
            name = line.split(":", 1)[1].strip()
            rel = None
        elif line.startswith("path:"):
            rel = line.split(":", 1)[1].strip()
    if name and rel:
        out[name] = base / rel
    return out


def scan(root_dir: Path | None = None) -> dict[str, Path]:
    """扫描根目录下两层，返回 {仓库名: 路径}。用于索引缺失或过期时兜底。"""
    base = Path(root_dir) if root_dir else root()
    out: dict[str, Path] = {}
    if not base.is_dir():
        return out
    for group in sorted(base.iterdir()):
        if not group.is_dir() or group.name.startswith("."):
            continue
        for repo in sorted(group.iterdir()):
            if repo.is_dir() and not repo.name.startswith("."):
                out[repo.name] = repo
    return out


def all_repos(root_dir: Path | None = None) -> dict[str, Path]:
    """全部仓库。索引优先，缺的用扫描补齐。"""
    base = Path(root_dir) if root_dir else root()
    found = scan(base)
    found.update(read_index(base))
    return found


def path_for(name: str, root_dir: Path | None = None) -> Path | None:
    """按仓库名取路径；不存在返回 None。

    先按目录名直接匹配，再试 SLUG_ALIASES 别名——wiki 项目 slug 与仓目录名
    不一定同名（`tgi` → `text-generation-inference`）。
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return None
    repos = all_repos(root_dir)
    found = repos.get(name)
    if found is not None:
        return found
    alias = SLUG_ALIASES.get(name)
    if alias:
        return repos.get(alias)
    return None


def require(name: str, root_dir: Path | None = None) -> Path:
    """同 path_for，但不存在时抛 FileNotFoundError 并给出可操作提示。"""
    found = path_for(name, root_dir)
    if found is None:
        base = Path(root_dir) if root_dir else root()
        raise FileNotFoundError(
            f"找不到仓库 {name!r} 的本地源码。已查：{base}（INDEX.yml 与两层目录扫描）。"
            f"请先执行 python scripts/wiki/repo_cache.py 拉取，或用环境变量 "
            f"{ENV_ROOT} 指向实际位置。"
        )
    return found
