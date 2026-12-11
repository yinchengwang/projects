# -*- coding: utf-8 -*-
"""wiki_viz_lint 的「禁文本图」用例。

这两条门禁是用户否决意见的直接落地：
- 不要 mermaid（原话：「不要 mermaid，要 html 上常显示的那种动图」）
- 不要静态文本框图（再次否决：「不是把文字画成框就行」）

单独一个测试文件而不是并进 test_wiki_viz_lint：那边测的是「占位⇄文件对应」与
html 合规，这边测的是**正文里不许出现哪两类东西**。混在一起会让失败信息指向错误的层。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wiki_viz_lint import lint_project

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

GOOD_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><title>t</title></head><body>
<!-- viz: project=demo feature={feature}
     source: src/a.c#Alpha
     kind: struct-layout
     steps: 1 -->
<div id="app"></div>
<script>document.getElementById("app").textContent="ok";</script>
</body></html>
"""


def _mk(root, version=2, body="", with_viz=True, feature="demo"):
    project = os.path.join(root, "demo")
    os.makedirs(os.path.join(project, "_viz"), exist_ok=True)
    src = os.path.join(root, "repo", "src")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "a.c"), "w", encoding="utf-8") as f:
        f.write("int Alpha(void){return 0;}\n")

    parts = [FM.format(feature=feature, version=version)]
    if with_viz:
        parts.append('<figure class="wiki-viz" data-viz="v1" data-kind="struct-layout" '
                     'data-title="图"></figure>\n')
    parts.append(body)
    with open(os.path.join(project, "a01-demo.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(parts))
    if with_viz:
        with open(os.path.join(project, "_viz", "v1.html"), "w", encoding="utf-8") as f:
            f.write(GOOD_HTML.format(feature=feature))
    return project, os.path.join(root, "repo")


class TestMermaidRejected(unittest.TestCase):
    def test_backtick_mermaid_fence_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="```mermaid\ngraph TD\n  A-->B\n```\n")
            errors = lint_project(project, repo)
            self.assertTrue(any("mermaid" in e for e in errors), errors)

    def test_tilde_mermaid_fence_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="~~~mermaid\nflowchart LR\n  A-->B\n~~~\n")
            errors = lint_project(project, repo)
            self.assertTrue(any("mermaid" in e for e in errors), errors)

    def test_mermaid_word_in_prose_is_fine(self):
        # 正文里讨论「为什么不用 mermaid」不该被判违规。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="本节说明为什么不用 mermaid 画这张图。\n")
            self.assertEqual(lint_project(project, repo), [])


class TestAsciiArtRejected(unittest.TestCase):
    BOX = (
        "```\n"
        "  ┌────────┬────────┐\n"
        "  │ 页头   │ 槽位   │\n"
        "  └────────┴────────┘\n"
        "```\n"
    )

    def test_box_drawing_in_fence_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body=self.BOX)
            errors = lint_project(project, repo)
            self.assertTrue(any("ASCII 框图" in e for e in errors), errors)

    def test_box_drawing_in_tilde_fence_also_fails(self):
        # ~~~ 围栏与 ``` 等价，不能只查一种。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="~~~\n  ┌──┐\n  └──┘\n~~~\n")
            errors = lint_project(project, repo)
            self.assertTrue(any("ASCII 框图" in e for e in errors), errors)

    def test_box_drawing_outside_fence_is_fine(self):
        # 正文里说「用 ┌─┐ 这类字符」不算画图。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="不要用 ┌──┐ 这类字符合成框。\n")
            self.assertEqual(lint_project(project, repo), [])

    def test_plain_ascii_table_allowed(self):
        # 纯 +---+ 的表格算「文本表格」不算「文本图」，不拦。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="```\n+------+------+\n| a    | b    |\n+------+------+\n```\n")
            self.assertEqual(lint_project(project, repo), [])


class TestV1StillExempt(unittest.TestCase):
    def test_v1_page_with_mermaid_not_flagged(self):
        # 存量 v1 页里若有 mermaid，不该让整个项目瞬时全红——迁移按批次推进。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, version=1, body="```mermaid\ngraph TD\n A-->B\n```\n",
                                with_viz=False)
            self.assertEqual(lint_project(project, repo), [])

    def test_v2_page_with_mermaid_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, version=2, body="```mermaid\ngraph TD\n A-->B\n```\n",
                                with_viz=False)
            errors = lint_project(project, repo)
            self.assertTrue(any("mermaid" in e for e in errors), errors)


class TestErrorHasLineNumber(unittest.TestCase):
    def test_reports_line_and_actionable_hint(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mk(d, body="正文一段。\n\n```mermaid\ngraph TD\n A-->B\n```\n")
            errors = lint_project(project, repo)
            joined = "\n".join(errors)
            self.assertIn("行", joined, "错误信息要带行号")
            self.assertIn("_viz/", joined, "要指出改写到哪")


if __name__ == "__main__":
    unittest.main()
