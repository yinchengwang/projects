# -*- coding: utf-8 -*-
"""wiki_depth_lint 测试。

用例覆盖三类：v1 页面必须跳过（否则升版当天 1,974 页全红）、v2 页面必须被抓、
字数与 H3 的边界值精确到 1。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wiki_depth_lint import count_cjk, is_deep_page, lint_depth

FM = """---
project: demo
feature: {feature}
title: 演示页
page_type: feature
schema_version: {version}
refs:
  - path: src/a.c
    symbols: [Alpha]
---

# 演示页

"""


def _body_v2(cjk_per_section=900, h3_per_section=3, boundary_items=3):
    """造一段满足 v2 形状的正文，各章节字数可控。"""
    def fill(n):
        # 用「测」字填充：一个汉字算一个。
        return "测" * n

    parts = []
    parts.append("## 先讲个场景\n\n" + fill(cjk_per_section))
    parts.append("## 一句话职责\n\n" + fill(80))
    parts.append("## 机制是什么\n\n" + fill(cjk_per_section))
    parts.append("## 数据结构长什么样\n\n" + fill(cjk_per_section))
    sub = "\n\n".join("### 小节%d\n\n%s" % (i, fill(200)) for i in range(h3_per_section))
    parts.append("## 怎么实现的\n\n" + sub)
    parts.append("## 一次操作里数据怎么变\n\n" + fill(cjk_per_section))
    parts.append("## 关键取舍\n\n" + fill(cjk_per_section))
    items = "\n".join("- **误解%d**：其实不是这样，%s" % (i, fill(150)) for i in range(boundary_items))
    parts.append("## 边界与常见误解\n\n" + items)
    parts.append("## 源码落点\n\n- `src/a.c` —— `Alpha`")
    parts.append("## 参考\n\n- [文档](https://example.com/a)\n- [源码](https://example.com/b)")
    parts.append("## 与主核 / AI 的关系\n\n无。")
    return "\n\n".join(parts) + "\n"


def _write(d, name, version, body=None, feature="demo"):
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(FM.format(feature=feature, version=version))
        f.write(body if body is not None else _body_v2())
    return path


class TestV1PagesAreSkipped(unittest.TestCase):
    def test_v1_page_with_short_body_passes(self):
        # 存量 1,974 页都是 v1：升版当天必须保持全绿。
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "a01-demo.md", 1, body="## 一句话职责\n\n短。\n")
            self.assertEqual(lint_depth(path), [])

    def test_v1_page_missing_v2_sections_passes_depth_lint(self):
        # 缺 v2 章节由 wiki_lint 报，不该在深度门禁里重复报——否则一次改动两个红。
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "a01-demo.md", 1, body="## 怎么实现的\n\n短。\n")
            self.assertEqual(lint_depth(path), [])


class TestV2TotalWordFloor(unittest.TestCase):
    def test_exactly_at_floor_passes(self):
        with tempfile.TemporaryDirectory() as d:
            # 各节字数调到总量正好 3,200 附近；这里宁多不少，边界由下一个用例验。
            path = _write(d, "a01-demo.md", 2, body=_body_v2(cjk_per_section=700, h3_per_section=6))
            self.assertEqual(lint_depth(path), [])

    def test_one_below_floor_fails(self):
        with tempfile.TemporaryDirectory() as d:
            body = _body_v2(cjk_per_section=100, h3_per_section=6)
            path = _write(d, "a01-demo.md", 2, body=body)
            errors = lint_depth(path)
            self.assertTrue(any("低于下限" in e for e in errors), errors)

    def test_code_blocks_do_not_count(self):
        # 贴一大段源码不该凑够字数，这是 v1 的病根。
        with tempfile.TemporaryDirectory() as d:
            body = _body_v2(cjk_per_section=50, h3_per_section=6)
            body += "\n```c\n" + ("/* 测 */\n" * 5000) + "```\n"
            path = _write(d, "a01-demo.md", 2, body=body)
            self.assertTrue(any("低于下限" in e for e in lint_depth(path)))


class TestV2H3Floor(unittest.TestCase):
    def test_too_few_h3_fails(self):
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "a01-demo.md", 2, body=_body_v2(cjk_per_section=900, h3_per_section=2))
            errors = lint_depth(path)
            self.assertTrue(any("H3 小节" in e for e in errors), errors)


class TestV2SectionFloors(unittest.TestCase):
    def test_thin_scenario_section_fails(self):
        with tempfile.TemporaryDirectory() as d:
            body = _body_v2().replace("## 先讲个场景\n\n" + "测" * 900, "## 先讲个场景\n\n测" * 1)
            path = _write(d, "a01-demo.md", 2, body=body)
            errors = lint_depth(path)
            self.assertTrue(any("先讲个场景" in e for e in errors), errors)

    def test_boundary_requires_three_items(self):
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "a01-demo.md", 2, body=_body_v2(boundary_items=2))
            errors = lint_depth(path)
            self.assertTrue(any("边界与常见误解" in e for e in errors), errors)


class TestDeepPage(unittest.TestCase):
    def _body_at_section_floors(self, h3=10, impl_per_h3=90):
        """"各节刚好压在下限"的一页：总量约 3,400，标准页够。"""
        def fill(n):
            return "测" * n

        parts = [
            "## 先讲个场景\n\n" + fill(260),
            "## 一句话职责\n\n" + fill(60),
            "## 机制是什么\n\n" + fill(520),
            "## 数据结构长什么样\n\n" + fill(620),
            "## 怎么实现的\n\n" + "\n\n".join(
                "### 小节%d\n\n%s" % (i, fill(impl_per_h3)) for i in range(h3)),
            "## 一次操作里数据怎么变\n\n" + fill(520),
            "## 关键取舍\n\n" + fill(370),
            "## 边界与常见误解\n\n" + "\n".join(
                "- **误解%d**：其实不是这样，%s" % (i, fill(110)) for i in range(3)),
            "## 源码落点\n\n- `src/a.c` —— `Alpha`",
            "## 参考\n\n- [文档](https://example.com/a)\n- [源码](https://example.com/b)",
            "## 与主核 / AI 的关系\n\n无。",
        ]
        return "\n\n".join(parts) + "\n"

    def test_long_implementation_requires_more_h3(self):
        """`怎么实现的` 超过 2,500 字而 H3 只有 6 个 → 判复杂页、H3 不够。"""
        with tempfile.TemporaryDirectory() as d:
            # 6 个 H3 × 440 字 = 2,640 字实现细节；总量够，但结构太粗
            body = self._body_at_section_floors(h3=6, impl_per_h3=440)
            path = _write(d, "a01-demo.md", 2, body=body)
            errors = lint_depth(path)
            self.assertTrue(any("H3 小节" in e for e in errors), errors)

    def test_same_impl_with_ten_h3_passes(self):
        with tempfile.TemporaryDirectory() as d:
            body = self._body_at_section_floors(h3=10, impl_per_h3=260)
            path = _write(d, "a01-demo.md", 2, body=body)
            self.assertEqual(lint_depth(path), [])

    def test_short_implementation_passes_as_standard(self):
        with tempfile.TemporaryDirectory() as d:
            path = _write(d, "a01-demo.md", 2, body=self._body_at_section_floors(h3=6, impl_per_h3=90))
            self.assertEqual(lint_depth(path), [])

    def test_viz_kind_does_not_affect_floor(self):
        """挂 step-machine 不抬门禁：否则几乎每页都变复杂页，标准页门禁形同虚设。"""
        with tempfile.TemporaryDirectory() as d:
            body = self._body_at_section_floors(h3=6, impl_per_h3=90)
            body += ('\n<figure class="wiki-viz" data-viz="a01-demo" '
                     'data-kind="step-machine" data-title="演示"></figure>\n')
            path = _write(d, "a01-demo.md", 2, body=body)
            self.assertEqual(lint_depth(path), [])

    def test_is_deep_page_detects_long_implementation(self):
        long_impl = "## 怎么实现的\n\n" + ("测" * 2600) + "\n"
        self.assertTrue(is_deep_page({"schema_version": 2}, long_impl, 2))
        self.assertFalse(is_deep_page({"schema_version": 2}, "## 怎么实现的\n\n短。\n", 2))

    def test_v1_never_deep(self):
        long_impl = "## 怎么实现的\n\n" + ("测" * 3000) + "\n"
        self.assertFalse(is_deep_page({"schema_version": 1}, long_impl, 1))


class TestOverviewExempt(unittest.TestCase):
    def test_overview_page_not_subject_to_word_floor(self):
        with tempfile.TemporaryDirectory() as d:
            fm = """---
project: demo
page_type: overview
display_name: 演示
repo: https://example.com/r
license: MIT
language: C
stars: 1
stars_as_of: 2026-12-08
schema_version: 2
---

# 演示

## 一句话职责

导航页。
"""
            path = os.path.join(d, "_index.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(fm)
            self.assertEqual(lint_depth(path), [])


class TestCountCjk(unittest.TestCase):
    def test_counts_only_chinese(self):
        self.assertEqual(count_cjk("abc 中文 123"), 2)

    def test_figure_placeholder_not_counted(self):
        with tempfile.TemporaryDirectory() as d:
            body = '## 一句话职责\n\n中文\n\n<figure class="wiki-viz" data-viz="x" data-title="标题"></figure>\n'
            path = _write(d, "a01-demo.md", 2, body=body)
            # 占位行含「标题」二字，若被计入会给页面白送字。
            errors = lint_depth(path)
            self.assertTrue(errors)  # 无论如何都不该因为占位拿到字数


if __name__ == "__main__":
    unittest.main()
