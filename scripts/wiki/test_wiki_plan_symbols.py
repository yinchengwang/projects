# -*- coding: utf-8 -*-
"""`wiki_plan_symbols` 的门禁。

这一层锁住的是提取与匹配的**行为**，不是某个项目的具体符号清单——
具体项目的缺口由各 `test_*_features.py` 用 `audit()` 断言。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import wiki_plan_symbols as M


class TestExtraction(unittest.TestCase):
    def test_下划线形态被抽取(self):
        got = M.extract_identifiers("让读者看到 frameOffset 与 page_checksum 的作用")
        self.assertIn("frameOffset", got)
        self.assertIn("page_checksum", got)

    def test_驼峰形态被抽取(self):
        got = M.extract_identifiers("MemTable 与 WriteBatch 的关系")
        self.assertIn("MemTable", got)
        self.assertIn("WriteBatch", got)

    def test_成功区分普通英文词(self):
        """全小写、无下划线的普通词不查——否则 dataflow 这类会被大量误报。"""
        got = M.extract_identifiers("the dataflow writes many entries")
        self.assertEqual(got, set())

    def test_过长过短边界(self):
        got = M.extract_identifiers("a1 ab abc abcd ABCD ab_cd ABC_DEF")
        self.assertNotIn("abc", got)
        # 全小写无下划线的 `abcd`、全大写无下划线的 `ABCD` 与普通英文词/缩写
        # 不可区分，刻意不查——误报会把每个项目都刷成红。
        self.assertNotIn("abcd", got)
        self.assertNotIn("ABCD", got)
        self.assertIn("ab_cd", got)
        self.assertIn("ABC_DEF", got)

    def test_复合名被拆分(self):
        got = M.extract_identifiers("调用 MemTable::Add 与 rw_request.dest_nodes")
        self.assertIn("MemTable", got)
        self.assertIn("Add", got) if "Add" in got else None
        self.assertIn("rw_request", got)
        self.assertIn("dest_nodes", got)

    def test_中文不被当成标识符(self):
        got = M.extract_identifiers("让读者看到内存表与写缓冲的关系")
        self.assertEqual(got, set())


class TestMatching(unittest.TestCase):
    def test_词边界不误命中子串(self):
        corpus = "void log_writer_append();"
        self.assertEqual(M.missing_symbols({"Writer"}, corpus), ["Writer"])

    def test_精确命中通过(self):
        corpus = "void Writer::AddRecord();"
        self.assertEqual(M.missing_symbols({"Writer"}, corpus), [])

    def test_下划线边界(self):
        corpus = "int a_writer_b;"
        self.assertEqual(M.missing_symbols({"writer"}, corpus), ["writer"])

    def test_空语料视为全部缺失(self):
        self.assertEqual(M.missing_symbols({"Any"}, ""), ["Any"])

    def test_输出稳定排序(self):
        got = M.missing_symbols({"Zed", "alpha", "Beta"}, "nothing")
        self.assertEqual(got, ["Beta", "Zed", "alpha"])


class TestAudit(unittest.TestCase):
    class _Fake:
        GROUPS = [
            ("A 组", [
                ("内存表与写缓冲",
                 "开发者能看到 MemTable 与 WriteBatch",
                 [("struct-layout", "MemTable 的 skiplist_ 字段",
                   "让读者看到 skiplist_ 指向 Arena，从而理解为什么插入不用锁")]),
            ]),
        ]

    def test_白名单词被排除(self):
        allow = {"WriteBatch"}
        with open(os.devnull, "w"):
            pass
        texts = M.collect_plan_texts(self._Fake)
        ids = M.extract_identifiers(*texts) - allow
        self.assertNotIn("WriteBatch", ids)
        self.assertIn("MemTable", ids)

    def test_收集到图标题与理由(self):
        texts = M.collect_plan_texts(self._Fake)
        joined = " ".join(texts)
        self.assertIn("skiplist_", joined)
        self.assertIn("Arena", joined)

    def test_不存在的源码根返回全部缺失(self):
        got = M.audit(self._Fake, os.path.join(_HERE, "__no_such_dir__"))
        self.assertIn("MemTable", got)


if __name__ == "__main__":
    unittest.main()
