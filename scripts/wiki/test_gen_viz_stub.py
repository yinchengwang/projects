# -*- coding: utf-8 -*-
"""gen_viz_stub 测试：抽字段正确、不猜偏移、TODO 显式可见。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gen_viz_stub import (
    collect_typedefs, guess_size, read_struct, render, resolve_size,
)

HEADER_C = """
typedef uint16 LocationIndex;
typedef uint64 XLogRecPtr;

typedef struct PageHeaderData
{
    XLogRecPtr pd_lsn;
    uint16     pd_checksum;
    uint16     pd_flags;
    LocationIndex pd_lower;
    LocationIndex pd_upper;
    LocationIndex pd_special;
    uint16     pd_pagesize_version;
    TransactionId pd_prune_xid;
    ItemIdData pd_linp[FLEXIBLE_ARRAY_MEMBER];
} PageHeaderData;
"""


class TestReadStruct(unittest.TestCase):
    def _write(self, d, name, text):
        path = Path(d) / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_extracts_fields_in_order(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "bufpage.h", HEADER_C)
            fields = read_struct(path, "PageHeaderData")
            names = [name for _, name in fields]
            self.assertEqual(
                names,
                ["pd_lsn", "pd_checksum", "pd_flags", "pd_lower", "pd_upper",
                 "pd_special", "pd_pagesize_version", "pd_prune_xid", "pd_linp"],
            )

    def test_comments_are_removed(self):
        text = HEADER_C.replace("uint16     pd_flags;", "uint16 pd_flags;  /* 标志位 */")
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "x.h", text)
            fields = dict((n, t) for t, n in read_struct(path, "PageHeaderData"))
            self.assertEqual(fields["pd_flags"], "uint16")

    def test_wrong_struct_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "x.h", HEADER_C)
            self.assertEqual(read_struct(path, "NoSuchStruct"), [])

    def test_array_member_kept(self):
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "x.h", HEADER_C)
            fields = dict((n, t) for t, n in read_struct(path, "PageHeaderData"))
            self.assertIn("pd_linp", fields)

    def test_pointer_becomes_pointer_type(self):
        text = "typedef struct Foo {\n  char *label;\n  int count;\n} Foo;\n"
        with tempfile.TemporaryDirectory() as d:
            path = self._write(d, "x.h", text)
            fields = dict((n, t) for t, n in read_struct(path, "Foo"))
            self.assertEqual(fields["label"], "pointer")


class TestTypedefResolution(unittest.TestCase):
    def test_collects_aliases_across_repo(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "a.h").write_text("typedef uint16 LocationIndex;\n", encoding="utf-8")
            (Path(d) / "sub").mkdir()
            (Path(d) / "sub" / "b.h").write_text("typedef LocationIndex ShortIndex;\n", encoding="utf-8")
            aliases = collect_typedefs(Path(d))
            self.assertEqual(aliases["LocationIndex"], "uint16")
            self.assertEqual(aliases["ShortIndex"], "LocationIndex")

    def test_resolve_follows_chain(self):
        aliases = {"LocationIndex": "uint16", "ShortIndex": "LocationIndex"}
        self.assertEqual(resolve_size("ShortIndex", aliases), 2)

    def test_unknown_type_returns_none(self):
        self.assertIsNone(resolve_size("Mystery", {}))

    def test_direct_builtin(self):
        self.assertEqual(guess_size("uint16", {}), 2)
        self.assertEqual(guess_size("uint64", {}), 8)


class TestRender(unittest.TestCase):
    def test_offset_is_todo_not_guessed(self):
        """核心约束：偏移必须留 TODO，脚本不许猜。"""
        html = render("struct-layout", "demo", "feat",
                      ["src/a.h#Foo"], [("uint16", "flags")], "标题", {})
        self.assertIn("offset: TODO", html)
        self.assertIn("TOTAL = TODO", html)

    def test_header_declares_kind_and_source(self):
        html = render("struct-layout", "demo", "feat",
                      ["src/a.h#Foo"], [("uint16", "flags")], "标题", {})
        self.assertIn("kind: struct-layout", html)
        self.assertIn("source: src/a.h#Foo", html)
        self.assertIn("project=demo", html)

    def test_step_machine_header_has_steps(self):
        html = render("step-machine", "demo", "feat",
                      ["src/a.c#Alpha"], [], "标题", {})
        self.assertIn("steps: 3", html)

    def test_field_size_prefilled_from_typedef(self):
        html = render("struct-layout", "demo", "feat", ["src/a.h#Foo"],
                      [("LocationIndex", "pd_lower")], "标题", {"LocationIndex": "uint16"})
        self.assertIn('name: "pd_lower", type: "LocationIndex", size: 2', html)

    def test_unknown_size_stays_todo(self):
        html = render("struct-layout", "demo", "feat", ["src/a.h#Foo"],
                      [("Mystery", "x")], "标题", {})
        self.assertIn("size: TODO", html)

    def test_todo_marker_is_visible_to_writer(self):
        html = render("struct-layout", "demo", "feat", ["src/a.h#Foo"],
                      [("uint16", "f")], "标题", {})
        self.assertIn("尚未填入真实数值", html)

    def test_all_kinds_render(self):
        for kind in ("struct-layout", "space-scale", "step-machine"):
            html = render(kind, "demo", "feat", ["src/a.c#Alpha"], [], "标题", {})
            self.assertIn("kind: " + kind, html, kind)
            self.assertGreater(len(html), 2000, kind)


class TestNoExternalAssets(unittest.TestCase):
    def test_rendered_html_has_no_external_script(self):
        # 单文件自包含是硬约束，生成器不能引入 CDN。
        import re
        for kind in ("struct-layout", "space-scale", "step-machine"):
            html = render(kind, "demo", "feat", ["src/a.c#Alpha"], [("uint16", "f")], "标题", {})
            for tag in ("<script", "<link", "<img"):
                for m in re.finditer(re.escape(tag) + r"[^>]*", html, re.IGNORECASE):
                    self.assertNotIn("http://", m.group(0).lower(), kind)
                    self.assertNotIn("https://", m.group(0).lower(), kind)


if __name__ == "__main__":
    unittest.main()
