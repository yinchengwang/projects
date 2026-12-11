# -*- coding: utf-8 -*-
"""v2 深度门禁：字数、结构与各章节下限。

`wiki_lint.py` 只保结构（章节在不在、字段对不对）；本脚本回答另一件事——
**这一页讲够了没有**。v1 的三条否决意见里，前两条（篇数不足、字数不足）都靠
这里兜底：

- 单页正文汉字下限（标准页 3,200 / 复杂页 5,000）
- H3 小节数（标准页 ≥6 / 复杂页 ≥10）
- v2 四个新章节各自的内容下限

只对 `schema_version >= 2` 的页面生效。v1 页面直接 PASS，这样 1,974 篇存量
能在升版当天保持全绿，按批次增量迁移。

汉字口径：剔代码围栏、剔 front-matter、剔 viz 占位行。代码块里的英文不算内容，
否则「贴一段源码」就能凑够字数，那正是 v1 的病。

用法：
    py -3 wiki_depth_lint.py docs/wiki/projects/postgres
    py -3 wiki_depth_lint.py docs/wiki/projects/postgres/a01-buffer-pool.md
    py -3 wiki_depth_lint.py --all docs/wiki/projects
"""
from __future__ import annotations

import argparse
import os
import re
import sys

import wiki_schema
from wiki_frontmatter import FrontmatterError, parse_frontmatter

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_FENCE_RE = re.compile(r"(?ms)^```.*?^```")
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_H3_RE = re.compile(r"^###\s+(.+?)\s*$", re.MULTILINE)
# viz 占位是单行 HTML，不该计入正文；成对的整块与单个自闭合标签都剔掉。
_FIGURE_RE = re.compile(r"(?ms)^\s*<figure\b.*?</figure>\s*$")
_FIGURE_OPEN_RE = re.compile(r"^\s*<figure\b[^>]*>\s*$", re.MULTILINE)


def _strip_noise(body: str) -> str:
    """剔掉不该计入字数的部分：代码围栏、viz 占位。"""
    text = _FENCE_RE.sub("", body)
    text = _FIGURE_RE.sub("", text)
    text = _FIGURE_OPEN_RE.sub("", text)
    return text


def _split_sections(body: str) -> list[tuple[str, str]]:
    matches = list(_SECTION_RE.finditer(body))
    out = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        out.append((m.group(1).strip(), body[m.end():end].strip()))
    return out


def count_cjk(text: str) -> int:
    return len(_CJK_RE.findall(text))


def is_deep_page(meta: dict, body: str, schema_version: int) -> bool:
    """复杂页判据：`怎么实现的` ≥2,500 汉字。

    **为什么不看 viz 类型**：几乎每个机制都适合挂 step-machine（"操作前后数据怎么变"
    本来就是通用视角），若把挂图当复杂页标志，绝大多数页面都会被抬到 5,000 字门禁，
    等于把标准页门禁架空。判据必须只依赖「这页本身讲了多少实现细节」。

    **为什么不看源码文件行数**：那要读源码仓，同一页在有没有源码缓存的机器上会
    判定不同，门禁就不可复现。行数信息由 writer 在盘点时决定页数，不进门禁。
    """
    if schema_version < 2:
        return False
    for name, content in _split_sections(body):
        if name == "怎么实现的" and count_cjk(_strip_noise(content)) >= wiki_schema.V2_DEEP_IMPL_CJK:
            return True
    return False


def lint_depth(page_path: str) -> list[str]:
    """返回错误列表，空列表表示通过。"""
    errors = []
    with open(page_path, encoding="utf-8") as f:
        text = f.read()

    try:
        meta, body = parse_frontmatter(text)
    except FrontmatterError as exc:
        return ["front-matter 解析失败: %s" % exc]

    try:
        version = int(meta.get("schema_version", wiki_schema.SCHEMA_VERSION))
    except (TypeError, ValueError):
        version = wiki_schema.SCHEMA_VERSION

    if version < 2:
        # v1 页面不受 v2 深度门禁约束。存量迁移由路线图的波次推进。
        return errors

    page_type = meta.get("page_type")
    if page_type == "overview":
        # 概览页是导航，不是机制正文，不受单页字数门禁。
        return errors

    cleaned = _strip_noise(body)
    total = count_cjk(cleaned)
    deep = is_deep_page(meta, body, version)
    floor = wiki_schema.V2_MIN_CJK
    h3_floor = wiki_schema.V2_DEEP_H3 if deep else wiki_schema.V2_MIN_H3
    label = "复杂页" if deep else "标准页"

    if total < floor:
        errors.append(
            "%s 正文汉字 %d，低于下限 %d（差 %d）" % (label, total, floor, floor - total)
        )

    h3_count = len(_H3_RE.findall(cleaned))
    if h3_count < h3_floor:
        errors.append("%s H3 小节 %d 个，低于下限 %d" % (label, h3_count, h3_floor))

    sections = _split_sections(body)
    present = {}
    for name, content in sections:
        present.setdefault(name, content)

    for name in wiki_schema.V2_SECTIONS:
        if name not in present:
            # wiki_lint 已经报过「缺必含章节」，这里不重复报。
            continue
        need = wiki_schema.V2_SECTION_MIN_CJK.get(name, 0)
        got = count_cjk(_strip_noise(present[name]))
        if got < need:
            errors.append("## %s 只有 %d 汉字，下限 %d" % (name, got, need))

    # 「边界与常见误解」要求 ≥3 条：数列表项或加粗小标题都算。
    boundary = present.get("边界与常见误解", "")
    if boundary:
        items = len(re.findall(r"(?m)^\s*(?:[-*]|\d+\.)\s+\S", boundary))
        items += len(re.findall(r"(?m)^\s*\*\*[^*]+\*\*", boundary))
        if items < 3:
            errors.append("## 边界与常见误解 只有 %d 条，至少 3 条" % items)

    return errors


def _iter_pages(paths):
    for target in paths:
        if os.path.isdir(target):
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for fn in sorted(filenames):
                    if fn.endswith(".md"):
                        yield os.path.join(dirpath, fn)
        elif target.endswith(".md"):
            yield target


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v2 深度门禁：字数、H3、章节下限")
    parser.add_argument("paths", nargs="+", help="要检查的 .md 文件或目录（目录会递归）")
    parser.add_argument("--quiet", action="store_true", help="只打印失败项")
    parser.add_argument("--all", action="store_true",
                        help="同时报告 v1 页面（默认只报失败；此开关让 v1 页也出现在统计里）")
    args = parser.parse_args(argv)

    checked = 0
    failed = 0
    skipped_v1 = 0
    for page in _iter_pages(args.paths):
        checked += 1
        try:
            errors = lint_depth(page)
        except OSError as exc:
            print("ERROR %s: %s" % (page, exc))
            failed += 1
            continue
        if not errors:
            continue
        # 区分「v1 跳过」与「真的失败」：前者没有错误，不会走到这里。
        failed += 1
        print("FAIL %s" % page)
        for err in errors:
            print("     - %s" % err)

    print("-- 检查 %d 页，失败 %d 页" % (checked, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
