# -*- coding: utf-8 -*-
"""`wiki_figure_unique` 的门禁。"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import wiki_figure_unique as M


def _fake(groups):
    class _F:
        GROUPS = groups
    return _F


class TestNormalize(unittest.TestCase):
    def test_去掉虚词与标点(self):
        self.assertEqual(M.normalize_title("一次 complete 通知的轨迹"), "一次complete通知轨迹")

    def test_中英文混排不被压掉(self):
        norm = M.normalize_title("MemTable 的 skiplist_ 字段")
        self.assertIn("memtable", norm)
        self.assertIn("skiplist_", norm)

    def test_空标题返回空串(self):
        self.assertEqual(M.normalize_title(""), "")


class TestExactDuplicates(unittest.TestCase):
    def test_逐字重复被抓到(self):
        fake = _fake([
            ("A", [
                ("特性甲", "能做什么甲", [("trace-path", "一次 complete 通知的轨迹", "让读者看到 X 从而理解 Y")]),
            ]),
            ("B", [
                ("特性乙", "能做什么乙", [("trace-path", "一次 complete 通知的轨迹", "让读者看到 Z 从而理解 W")]),
            ]),
        ])
        dups = M.exact_duplicates(fake)
        self.assertEqual(len(dups), 1)
        self.assertEqual(dups[0][1], "一次 complete 通知的轨迹")

    def test_同特性内重复不算跨特性(self):
        fake = _fake([
            ("A", [
                ("特性甲", "能做什么", [
                    ("trace-path", "同一标题", "让读者看到 X 从而理解 Y"),
                    ("graph-relate", "同一标题", "让读者看到 Z 从而理解 W"),
                ]),
            ]),
        ])
        self.assertEqual(M.exact_duplicates(fake), [])


class TestNearDuplicates(unittest.TestCase):
    def test_一字之差被抓到(self):
        fake = _fake([
            ("A", [
                ("特性甲", "能力", [("trace-path", "一次 search 工具调用到 generated client 的轨迹",
                                  "让读者看到 X 从而理解 Y")]),
            ]),
            ("B", [
                ("特性乙", "能力", [("trace-path", "一次 search 工具到 generated client 的轨迹",
                                  "让读者看到 Z 从而理解 W")]),
            ]),
        ])
        dups = M.near_duplicates(fake)
        self.assertTrue(dups, "一字之差的标题应当被判为近似重复")
        self.assertGreaterEqual(dups[0][4], M.NEAR_DUP_THRESHOLD)

    def test_真不同的标题不误报(self):
        fake = _fake([
            ("A", [
                ("特性甲", "能力", [("struct-layout", "MemTable 的 skiplist_ 字段排布",
                                  "让读者看到 X 从而理解 Y")]),
            ]),
            ("B", [
                ("特性乙", "能力", [("sequence-diagram", "副本申请 HALT 锁到回送提交的往返",
                                     "让读者看到 Z 从而理解 W")]),
            ]),
        ])
        self.assertEqual(M.near_duplicates(fake), [])


if __name__ == "__main__":
    unittest.main()
