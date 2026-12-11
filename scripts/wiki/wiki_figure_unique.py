# -*- coding: utf-8 -*-
"""图标题唯一性门禁。

**为什么需要**：`TestFigurePlan.test_同一特性不重复用同一骨架` 只管「同一条特性内」，
跨特性的重复完全没人管。于是 mem0 有两条特性叫「过期记忆的隐藏与 show_expired」
与「过期日期的隐藏与 show_expired」，3 张图的骨架、标题、理由逐字相同；
quivr 有两组图只差一个「的」字；flink 有两张图标题**完全逐字相同**。
这些都被现有 10 类门禁放过了，只能靠人工审查抓。

本模块提供两条断言所需的能力：
  1. `exact_duplicates` —— 全项目图标题逐字重复
  2. `near_duplicates` —— 归一化后高度相似（去掉标点/空白/常见虚词）

阈值 0.88 是实践值：本仓 40 个项目的真实误报集中在 0.75–0.85
（同一机制的两个视角），≥0.88 基本只剩真重复。
"""
from __future__ import annotations

import re
import unicodedata

# 归一化时剔除的虚词与标点。它们不承载机制信息，只会把真重复的相似度拉低。
_FILLER_RE = re.compile(r"[的了是与和或在把对被让从到而及其之]|[\s，。、；：！？（）【】「」《》\"'`]")

# 相似度阈值。高于此值视为同一张图换了说法。
NEAR_DUP_THRESHOLD = 0.88


def normalize_title(title: str) -> str:
    """把标题压成只留机制词的形式，用于相似度比较。"""
    if not title:
        return ""
    text = unicodedata.normalize("NFKC", title)
    return _FILLER_RE.sub("", text).lower()


def _similarity(a: str, b: str) -> float:
    """归一化后的字符级相似度，用 difflib 的标准实现。"""
    from difflib import SequenceMatcher

    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def iter_figures(features_module):
    """产出 (feature, kind, title, why)。"""
    for _group, items in getattr(features_module, "GROUPS", []):
        for feature, _capability, figs in items:
            for kind, title, why in figs:
                yield feature, kind, title, why


def exact_duplicates(features_module) -> list[tuple]:
    """返回图标题逐字重复的成对记录 [(feature_a, title, feature_b), ...]。

    同特性内标题重复是正常的（同一机制的多张图可以同名不同骨架的错误另算），
    这里只报**跨特性**的逐字重复——那才是「一条机制拆成两页」的信号。
    """
    seen: dict[str, str] = {}
    dups = []
    for feature, _kind, title, _why in iter_figures(features_module):
        key = title.strip()
        if not key:
            continue
        owner = seen.get(key)
        if owner is None:
            seen[key] = feature
        elif owner != feature:
            dups.append((owner, key, feature))
    return dups


def near_duplicates(features_module, threshold: float = NEAR_DUP_THRESHOLD) -> list[tuple]:
    """返回归一化后相似度 ≥ 阈值的跨特性图对。

    只跨特性比较：同一特性内标题相似是正常的（同一机制的多张图）。
    """
    records = []
    for feature, kind, title, _why in iter_figures(features_module):
        norm = normalize_title(title)
        if norm:
            records.append((feature, kind, title, norm))

    dups = []
    for i in range(len(records)):
        for j in range(i + 1, len(records)):
            feat_a, _ka, title_a, norm_a = records[i]
            feat_b, _kb, title_b, norm_b = records[j]
            if feat_a == feat_b:
                continue
            score = _similarity(norm_a, norm_b)
            if score >= threshold:
                dups.append((feat_a, title_a, feat_b, title_b, round(score, 3)))
    return dups
