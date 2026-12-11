# -*- coding: utf-8 -*-
"""wiki_viz_lint 测试。

重点不在「能过」，而在**该拦的都拦得住**：占位与文件错配、source 造假、
外链、超大、步数不足、kind 不一致。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wiki_schema
from wiki_viz_lint import lint_project

PAGE_FM = """---
project: demo
feature: page-{n}
title: 页 {n}
page_type: feature
schema_version: 2
refs:
  - path: src/a.c
    symbols: [Alpha]
---

# 页 {n}

"""

GOOD_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>演示</title>
<style>body{font-family:sans-serif}</style></head><body>
<!-- viz: project=demo feature=page-1
     source: src/a.c#Alpha
     kind: step-machine
     steps: 4 -->
<div id="app"></div>
<script>document.getElementById("app").textContent = "ok";</script>
</body></html>
"""


def _mkproject(root):
    path = os.path.join(root, "demo")
    os.makedirs(os.path.join(path, "_viz"), exist_ok=True)
    src = os.path.join(root, "repo", "src")
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "a.c"), "w", encoding="utf-8") as f:
        f.write("int Alpha(void) { return 0; }\n")
    return path, os.path.join(root, "repo")


def _page(project, n, fig="<figure class=\"wiki-viz\" data-viz=\"v{n}\" data-kind=\"step-machine\" data-title=\"图\"></figure>"):
    body = PAGE_FM.format(n=n) + fig.format(n=n) + "\n\n## 一句话职责\n\n演示。\n"
    path = os.path.join(project, "a%02d-page.md" % n)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    return path


def _viz(project, n, html=GOOD_HTML):
    path = os.path.join(project, "_viz", "v%d.html" % n)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    return path


class TestHappyPath(unittest.TestCase):
    def test_matched_placeholder_and_file_passes(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1)
            self.assertEqual(lint_project(project, repo), [])


class TestMissingFile(unittest.TestCase):
    def test_placeholder_without_file_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            errors = lint_project(project, repo)
            self.assertTrue(any("viz 文件不存在" in e for e in errors), errors)


class TestOrphanFile(unittest.TestCase):
    def test_viz_file_without_page_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1)
            _viz(project, 9)  # 没有页面引用
            errors = lint_project(project, repo)
            self.assertTrue(any("孤儿" in e for e in errors), errors)


class TestDuplicateName(unittest.TestCase):
    def test_two_pages_same_viz_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            # 第二页复用 v1
            body = PAGE_FM.format(n=2) + '<figure class="wiki-viz" data-viz="v1"></figure>\n'
            with open(os.path.join(project, "a02-page.md"), "w", encoding="utf-8") as f:
                f.write(body)
            _viz(project, 1)
            errors = lint_project(project, repo)
            self.assertTrue(any("复用" in e for e in errors), errors)


class TestSourceValidation(unittest.TestCase):
    def test_missing_symbol_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace("src/a.c#Alpha", "src/a.c#NoSuchSymbol"))
            errors = lint_project(project, repo)
            self.assertTrue(any("符号未在文件中出现" in e for e in errors), errors)

    def test_missing_path_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace("src/a.c#Alpha", "src/nope.c#Alpha"))
            errors = lint_project(project, repo)
            self.assertTrue(any("路径不存在" in e for e in errors), errors)

    def test_source_without_symbol_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace("src/a.c#Alpha", "src/a.c"))
            errors = lint_project(project, repo)
            self.assertTrue(any("缺少 `#符号`" in e for e in errors), errors)

    def test_no_repo_root_only_shape_checked(self):
        with tempfile.TemporaryDirectory() as d:
            project, _ = _mkproject(d)
            _page(project, 1)
            _viz(project, 1)
            self.assertEqual(lint_project(project, None), [])


class TestExternalAssets(unittest.TestCase):
    def test_script_src_external_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace(
                '<div id="app"></div>',
                '<div id="app"></div><script src="https://cdn.example.com/x.js"></script>'))
            errors = lint_project(project, repo)
            self.assertTrue(any("外部资源" in e for e in errors), errors)

    def test_link_href_external_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace(
                "<title>演示</title>",
                '<title>演示</title><link rel="stylesheet" href="https://cdn.example.com/a.css">'))
            errors = lint_project(project, repo)
            self.assertTrue(any("外部资源" in e for e in errors), errors)

    def test_plain_url_in_comment_allowed(self):
        # 注释里写上游文档链接是可以的（用户要能溯源），不算加载外部资源。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace(
                "<body>", "<body>\n<!-- 参考 https://example.com/doc -->\n"))
            self.assertEqual(lint_project(project, repo), [])


class TestSize(unittest.TestCase):
    def test_oversize_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            big = GOOD_HTML.replace('<div id="app"></div>', '<div id="app"></div>' + "x" * wiki_schema.VIZ_MAX_BYTES)
            _viz(project, 1, big)
            errors = lint_project(project, repo)
            self.assertTrue(any("体积" in e for e in errors), errors)


class TestSteps(unittest.TestCase):
    def test_step_machine_needs_three_steps(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace("steps: 4", "steps: 2"))
            errors = lint_project(project, repo)
            self.assertTrue(any("steps=2" in e for e in errors), errors)

    def test_step_machine_without_steps_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            # 头部去掉 steps 行（缩进与换行都要精确匹配，否则替换不生效）
            _viz(project, 1, GOOD_HTML.replace("\n     steps: 4", ""))
            errors = lint_project(project, repo)
            self.assertTrue(any("没写 steps" in e for e in errors), errors)


class TestKind(unittest.TestCase):
    def test_unknown_kind_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, GOOD_HTML.replace("kind: step-machine", "kind: fancy-animation"))
            errors = lint_project(project, repo)
            self.assertTrue(any("不在允许集合" in e for e in errors), errors)

    def test_data_kind_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)  # 占位写 step-machine
            _viz(project, 1, GOOD_HTML.replace("kind: step-machine", "kind: struct-layout"))
            errors = lint_project(project, repo)
            self.assertTrue(any("不一致" in e for e in errors), errors)


class TestMissingHeader(unittest.TestCase):
    def test_no_header_fails(self):
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            _page(project, 1)
            _viz(project, 1, "<!doctype html><html><body>无声明</body></html>")
            errors = lint_project(project, repo)
            self.assertTrue(any("自声明头部" in e for e in errors), errors)


class TestV1Skipped(unittest.TestCase):
    def test_v1_page_ignored(self):
        # 存量 v1 页面没有 viz，不该被这道门禁判红。
        with tempfile.TemporaryDirectory() as d:
            project, repo = _mkproject(d)
            body = PAGE_FM.format(n=1).replace("schema_version: 2", "schema_version: 1")
            with open(os.path.join(project, "a01-page.md"), "w", encoding="utf-8") as f:
                f.write(body)
            self.assertEqual(lint_project(project, repo), [])


if __name__ == "__main__":
    unittest.main()
