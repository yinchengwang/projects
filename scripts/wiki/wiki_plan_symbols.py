# -*- coding: utf-8 -*-
"""特性清单正文里的标识符真实性审计。

**为什么需要这一层**：`test_*_features.py` 里的 `TestRealSymbols` 只校验
`SYMBOLS` 白名单表——它证明「我列进表里的这些词在源码里存在」，却不能证明
「我写在图标题和卡点理由里的那些词也真实」。于是出现了一类反复出现的缺陷：
白名单里的符号全真，但正文理由里另写了一个 `PGrnIsMeaningfulBorderValue`
（真名是 `PGrnIsMeaningfullMaxBorderValue`）这样的臆造词，门禁 9 完全查不到。

本模块把「正文里出现的英文标识符」抽出来，逐个回源码做**词边界**匹配，
统一产出缺口清单。它与 `SYMBOLS` 表是互补关系：
  - `SYMBOLS` 管「我承诺要讲的机制点确实存在」
  - 本模块管「我顺手写进理由里的词确实存在」

抽取规则（宁可漏、不可错）：
  1. 长度 ≥ 4，且以字母开头
  2. 至少含一个下划线，**或**同时含小写与大写（驼峰），**或**全大写且含下划线
  3. 排除纯中文、纯数字、URL 片段

匹配规则：
  - 用 `re.escape` + `(?<![A-Za-z0-9_])` / `(?![A-Za-z0-9_])` 做词边界，
    避免 `Writer` 命中 `log_writer` 这类子串假阳性
  - 允许 `::` 与 `.` 分隔的复合名：`MemTable::Add` 拆成两段分别校验
"""
from __future__ import annotations

import os
import re
from pathlib import Path

# 源码语料收集时跳过的目录：构建产物、第三方 vendored 代码、隐藏目录。
SKIP_DIRS = {
    ".git", ".github", "node_modules", "target", "build", "dist",
    "__pycache__", ".venv", "venv", "third_party", "third-party",
    "vendor", "vendored", "external",
}

# 扩展名 → 是否计入语料。只收源码与头文件，不收文档与测试数据。
#
# **CUDA 后缀必须有**：deepep 的 `kNumExperts`、`atomicAdd`、`gin_barrier`
# 全在 `.cu/.cuh` 里，漏了它们会把 52 条真符号误报成虚构。
SOURCE_SUFFIXES = {
    ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx",
    ".cu", ".cuh", ".hip", ".metal", ".cl",
    ".py", ".rs", ".go", ".java", ".scala", ".kt", ".js", ".ts", ".tsx",
    ".mjs", ".cjs", ".m", ".mm", ".sql", ".lua", ".ex", ".exs", ".erl",
    ".proto", ".thrift", ".yaml", ".yml", ".toml", ".cfg", ".conf",
}

# 抽取候选标识符的原始 token 正则。允许 `::`、`.`、`->` 连接，稍后再拆。
_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\s*(?:::|\.|->)\s*[A-Za-z_][A-Za-z0-9_]*)*")

# 复合名拆分符。`MemTable::Add` → ["MemTable", "Add"]；`a.b` → ["a", "b"]。
_SPLIT_RE = re.compile(r"\s*(?:::|->|\.)\s*")

# 判定「像标识符」的形态。
_HAS_UNDERSCORE = re.compile(r"_")


def _case_transitions(token: str) -> int:
    """数大小写切换次数，用来区分 `MemTable` 与 `Default`。

    这条判据取代了「同时含大小写」——那条太松：`Default`、`Start`、`Async`、
    `Exec`、`Abort`、`Append`、`Create` 这些句首大写的普通英文词全被判成
    标识符，40 个项目一口气报出 300+ 条假缺口，把真问题淹掉了。

    实测分界：真标识符的大小写切换 ≥ 2（`MemTable` 3 次、`frameOffset` 2 次、
    `CheckProbes` 3 次），普通英文词只有 1 次（首字母大写后全小写）。
    全大写缩写（`LSN`）切成 0 次切换，但它们几乎都带下划线或已进白名单。
    """
    count = 0
    for prev, cur in zip(token, token[1:]):
        if prev.islower() and cur.isupper():
            count += 1
        elif prev.isupper() and cur.islower():
            count += 1
    return count


def looks_like_identifier(token: str) -> bool:
    """判断一个 token 是否值得回源码核对。

    **宁可漏、不可错**：假阳性的代价是每个项目都刷红、没人再看这份报告；
    漏掉的代价是偶尔放过一个臆造词，由人工审查兜底（本仓历史上正是这么抓到的）。
    """
    if len(token) < 4:
        return False
    if not token[0].isalpha():
        return False
    if not token.isascii():
        return False
    if _HAS_UNDERSCORE.search(token):
        return True
    # 无下划线时，只有大小写切换 ≥ 2 的驼峰/帕斯卡词才算标识符。
    return _case_transitions(token) >= 2


def extract_identifiers(*texts: str) -> set[str]:
    """从若干段文本里抽出全部候选标识符（已拆分复合名）。"""
    found: set[str] = set()
    for text in texts:
        if not text:
            continue
        for match in _TOKEN_RE.finditer(text):
            raw = match.group(0)
            for part in _SPLIT_RE.split(raw):
                part = part.strip()
                if part and looks_like_identifier(part):
                    found.add(part)
    return found


def collect_plan_texts(features_module) -> list[str]:
    """从特性清单模块收集全部「正文」文本。

    收集范围刻意包含特性名与能力描述：审查证明缺陷同样出现在这两处，
    不只是图理由。分组名不计入——它是分类标签，常含项目代号而非符号。
    """
    texts: list[str] = []
    for _group, items in getattr(features_module, "GROUPS", []):
        for feature, capability, figs in items:
            texts.append(feature)
            texts.append(capability)
            for _kind, title, why in figs:
                texts.append(title)
                texts.append(why)
    return texts


# 语料分词的单一正则。**这一条是性能关键**：早先对每个 token 用
# `re.search` 单独扫全语料，40 个项目 × 平均 8 个 token × 千万字符语料
# 要跑十几分钟。改成一次 `findall` 建集合后，同一份语料只扫一遍。
_CORPUS_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# 语料缓存：同一源码根在一次测试进程里只扫一次。
_CORPUS_CACHE: dict[tuple, frozenset] = {}


def build_corpus(root, suffixes=None) -> frozenset:
    """把源码树切成 token 集合。文件读失败就跳过，不让单个坏文件中断审计。

    返回集合而不是整段文本：调用方只做成员判断，不需要原文。
    """
    base = Path(root)
    if not base.is_dir():
        return frozenset()
    key = (str(base), tuple(sorted(suffixes or SOURCE_SUFFIXES)))
    if key in _CORPUS_CACHE:
        return _CORPUS_CACHE[key]

    allowed = set(suffixes or SOURCE_SUFFIXES)
    tokens: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if os.path.splitext(name)[1].lower() not in allowed:
                continue
            try:
                text = Path(dirpath, name).read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            tokens.update(_CORPUS_TOKEN_RE.findall(text))

    result = frozenset(tokens)
    _CORPUS_CACHE[key] = result
    return result


def missing_symbols(identifiers, corpus) -> list[str]:
    """返回语料里找不到的标识符，按字母序稳定输出。

    `corpus` 可以是 frozenset（`build_corpus` 的返回）或一段文本；后者只为
    兼容少量测试与手工调用，慢得多。
    """
    if isinstance(corpus, str):
        if not corpus:
            return sorted(identifiers)
        found = set(_CORPUS_TOKEN_RE.findall(corpus))
    else:
        found = corpus
    if not found:
        return sorted(identifiers)
    return sorted(token for token in identifiers if token not in found)


def audit(features_module, source_root, allowlist=frozenset(), suffixes=None) -> list[str]:
    """一站式审计：抽正文标识符 → 扫源码 → 减白名单 → 返回缺口。"""
    texts = collect_plan_texts(features_module)
    identifiers = extract_identifiers(*texts) - set(allowlist)
    corpus = build_corpus(source_root, suffixes)
    return missing_symbols(identifiers, corpus)
