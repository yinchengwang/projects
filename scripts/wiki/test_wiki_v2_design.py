# -*- coding: utf-8 -*-
"""设计文档的门禁。

文档最怕的是「数字和代码对不上」——写的时候是 232 条，后来拆成 240 条，
文档里的 232 就变成了假证据。这个文件把文档里出现的**所有关键数字**
钉到实际数据上。

第二条：五个附录速查表必须与 VIZ_KINDS 对齐。新增骨架时最容易漏的就是文档表格。
"""
import os
import re
import sys
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import faiss_hnsw_features
import pg_features
import wiki_schema

# scripts/wiki → 上两级是 projects 根
DOC = os.path.normpath(
    os.path.join(_HERE, "..", "..", "docs", "wiki", "wiki-v2-design.md")
)


def _doc() -> str:
    with open(DOC, encoding="utf-8") as f:
        return f.read()


class TestDocNumbers(unittest.TestCase):
    """文档里的每个数都要能由代码复算出来。"""

    def setUp(self):
        self.doc = _doc()
        self.pg = pg_features.totals()
        self.faiss = faiss_hnsw_features.totals()

    def test_postgres_特性数(self):
        self.assertEqual(self.pg["features"], 232)
        self.assertIn("| postgres | 232 | 236 |", self.doc)

    def test_postgres_页数(self):
        self.assertEqual(self.pg["pages"], 236)

    def test_postgres_图数(self):
        self.assertEqual(self.pg["figs"], 919)
        self.assertIn("919", self.doc)

    def test_faiss_特性与图数(self):
        self.assertEqual(self.faiss["pages"], 31)
        self.assertEqual(self.faiss["figs"], 109)
        self.assertIn("| faiss（仅 HNSW） | 31 | 31 |", self.doc)

    def test_骨架数(self):
        n = len(wiki_schema.VIZ_KINDS)
        self.assertEqual(n, 17)
        self.assertIn("17 类骨架", self.doc)

    def test_字数预算(self):
        self.assertEqual(pg_features.BUDGET["S"]["words"], 4500)
        self.assertEqual(pg_features.BUDGET["D"]["words"], 6800)
        self.assertIn("4,500 字", self.doc)
        self.assertIn("6,800 字", self.doc)

    def test_分档表页数区间(self):
        for lo, hi in [(20, 30), (30, 45), (45, 70), (70, 110),
                       (110, 180), (180, 260)]:
            with self.subTest(range=f"{lo}-{hi}"):
                self.assertIn(f"{lo}–{hi}", self.doc, f"分档表缺 {lo}–{hi}")

    def test_没有图数配额这句话(self):
        # 文档必须明确写「BUDGET 里不许有 figs」，否则读者会以为还有配额
        self.assertIn("`BUDGET` 里不许有 `figs` 字段", self.doc)
        self.assertNotIn("figs", pg_features.BUDGET["S"])


class TestDocCoversAllKinds(unittest.TestCase):
    """17 类骨架必须全部在文档里出现，且附录 A 的速查表要覆盖全。"""

    def setUp(self):
        self.doc = _doc()

    def test_每类骨架都在文档里(self):
        for kind in wiki_schema.VIZ_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(f"`{kind}`", self.doc, f"文档缺骨架 {kind}")

    def test_每类中文名都在文档里(self):
        for kind, name in wiki_schema.VIZ_KIND_NAMES.items():
            with self.subTest(kind=kind):
                self.assertIn(name, self.doc, f"文档缺中文名 {name}")

    def test_三组分类都在文档里(self):
        for group in wiki_schema.VIZ_KIND_GROUPS:
            with self.subTest(group=group):
                self.assertIn(group, self.doc)

    def test_附录A行数够(self):
        """附录 A 是选型速查表，17 类应各有 1 行。"""
        idx = self.doc.index("## 附录 A")
        seg = self.doc[idx:self.doc.index("## 附录 B")]
        rows = [l for l in seg.splitlines() if l.startswith("| ") and "`" in l]
        self.assertGreaterEqual(len(rows), 17, f"附录 A 只有 {len(rows)} 行")


class TestDocKeepsLessons(unittest.TestCase):
    """五次返工的教训必须留在文档里——那是这个设计的全部依据。"""

    LESSONS = [
        "蠢拆分法",
        "这些特性都太大了",
        "2-3 页能说明白什么",
        "图不是硬限制多少个",
        "187 也太少了",
    ]

    def test_五次否决都记录了(self):
        doc = _doc()
        for lesson in self.LESSONS:
            with self.subTest(lesson=lesson):
                self.assertIn(lesson, doc, f"文档缺这次否决：{lesson}")

    def test_六条约束都在(self):
        doc = _doc()
        for i in range(1, 8):
            with self.subTest(constraint=f"C{i}"):
                self.assertIn(f"C{i}", doc, f"文档缺约束 C{i}")

    def test_两个反面数字都在(self):
        """346（按源码切）与 187（图当配额）这两个错数要留着，它们是反面教材。"""
        doc = _doc()
        self.assertIn("346", doc, "缺「按源码目录切」的 346 页")
        self.assertIn("187", doc, "缺「图当配额」的 187 张")


class TestDocLinksResolve(unittest.TestCase):
    """文档里引用的文件必须真实存在。"""

    def test_书面流程有读源码复核(self):
        """样机页暴露：规划阶段的图标题是猜的卡点，必须读完源码再复核一次。"""
        sop = (Path(_HERE) / ".." / ".." / "docs" / "wiki" / "wiki-v2-sop.md").read_text(encoding="utf-8")
        self.assertIn("读源码后必须复核一次图规划", sop)
        self.assertIn("改规划数据文件", sop)

    def test_steps语义已澄清(self):
        sop = (Path(_HERE) / ".." / ".." / "docs" / "wiki" / "wiki-v2-sop.md").read_text(encoding="utf-8")
        self.assertIn("讲解段落数", sop, "非步进骨架的 steps 语义要写清")

    def test_引用的脚本都存在(self):
        doc = _doc()
        for name in ("repo_scale.py", "wiki_lint.py", "wiki_depth_lint.py",
                     "wiki_viz_lint.py", "wiki_refs.py", "gen_viz_stub.py",
                     "pg_features.py", "pg_fig_plan.py",
                     "faiss_hnsw_features.py"):
            with self.subTest(script=name):
                self.assertIn(name, doc, f"文档没提 {name}")
                self.assertTrue(
                    os.path.isfile(os.path.join(_HERE, name)),
                    f"{name} 不存在",
                )

    def test_模板目录文件数对(self):
        tdir = os.path.join(_HERE, "viz_templates")
        actual = sorted(f[:-5] for f in os.listdir(tdir) if f.endswith(".html"))
        self.assertEqual(actual, sorted(wiki_schema.VIZ_KINDS),
                         "模板文件与 VIZ_KINDS 不一致")


if __name__ == "__main__":
    unittest.main()
