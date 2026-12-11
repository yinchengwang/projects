# -*- coding: utf-8 -*-
"""postgres 特性清单的门禁。

四个真实风险，都来自前两版的返工：

1. **颗粒度回潮**：第 2 版算出 147 条「大特性」，你指出「都太大了」；第 1 版按源码
   模块切出 346 页，你指出「蠢拆分法」。这里用页数区间钉住颗粒度，
   两头都会红——太大（<200 条）或又滑回按文件切（>300 页）都不行。
2. **每页预算说不清**：你明确质问过「2-3 页能说明白什么？多少字不说，配多少图不说」。
   `BUDGET` 必须逐节对得上 v2 契约的每节下限，且图数密度要有实测依据。
3. **写成名词短语**：每条都要有一句「用户能做什么」，以能/可/不必/自动这类动词表述。
4. **文件级细节单独成页**：`.pgpass`、`int64 传递`、`排序基元` 这类必须并入能力页。
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
import pg_features
import wiki_schema


def _all_feats():
    return [(layer, feat, cap, n, lv) for layer, items in pg_features.LAYERS
            for feat, cap, n, lv in items]


class TestGranularity(unittest.TestCase):
    def test_特性条数在区间内(self):
        """233 条是细颗粒的结果。低于 200 说明又合并回大特性了。"""
        n = len(_all_feats())
        self.assertGreaterEqual(n, 200, f"只有 {n} 条，颗粒度太大")
        self.assertLessEqual(n, 320, f"{n} 条太多，可能在按函数切")

    def test_页数不回到按文件切(self):
        """第 1 版按源码模块切算出 346 页，被否决。"""
        t = pg_features.totals()
        self.assertLessEqual(t["pages"], 300, f"{t['pages']} 页，疑似又按源文件切")

    def test_一条特性最多两页(self):
        """一条特性拆成 3 页以上，说明它本该拆成两条特性。"""
        for layer, feat, cap, n, lv in _all_feats():
            with self.subTest(feature=feat):
                self.assertIn(n, (1, 2), f"{feat} 占了 {n} 页")

    def test_多页特性是少数(self):
        multi = [(f, n) for _, f, _, n, _ in _all_feats() if n > 1]
        self.assertLessEqual(len(multi), 12, f"多页特性 {len(multi)} 条，太多了：{multi}")


class TestCapabilitySentence(unittest.TestCase):
    VERBS = ("能", "可", "自动", "不必")

    def test_每条都有能力描述(self):
        for layer, feat, cap, n, lv in _all_feats():
            with self.subTest(feature=feat):
                self.assertTrue(cap, f"{feat} 缺描述")
                self.assertGreaterEqual(len(cap), 10, f"{feat}: 描述太短")
                self.assertTrue(any(v in cap for v in self.VERBS),
                                f"{feat}: 不像「用户能做什么」：{cap}")

    def test_特性名不重复(self):
        seen = {}
        for layer, feat, cap, n, lv in _all_feats():
            if feat in seen:
                self.fail(f"重复：{feat}（{seen[feat]} 与 {layer}）")
            seen[feat] = layer

    def test_深度标记合法(self):
        for layer, feat, cap, n, lv in _all_feats():
            with self.subTest(feature=feat):
                self.assertIn(lv, ("D", "S"))


class TestPageBudget(unittest.TestCase):
    """每页字数与图数必须能对上契约，不能是拍脑袋的平均值。"""

    def test_两种页型都有字数预算(self):
        for k in ("S", "D"):
            self.assertIn(k, pg_features.BUDGET)
            b = pg_features.BUDGET[k]
            for field in ("words", "h3"):
                self.assertIn(field, b, f"{k} 缺 {field}")

    def test_没有图数配额(self):
        """图数不能是配额。

        用户明确说过：「图不是硬限制多少个，是按照你觉得这个特性哪里需要图来解释
        会让人更好理解」。所以 BUDGET 里不许出现 figs 字段——一旦有现值，
        就会有人按「每页 4 图」去凑数。
        """
        for k in ("S", "D"):
            self.assertNotIn("figs", pg_features.BUDGET[k],
                             f"{k} 不该有图数配额，图清单在 pg_fig_plan.FIG_PLAN")

    def test_标准页字数高于契约下限总和(self):
        floor = sum(wiki_schema.V2_SECTION_MIN_CJK.values())
        self.assertGreater(pg_features.BUDGET["S"]["words"], floor,
                           "标准页预算不能低于契约下限")

    def test_深页字数高于深页下限(self):
        # 深页下限 = 各节下限之和 - 标准 impl 下限 + 深页 impl 下限
        floor = (sum(wiki_schema.V2_SECTION_MIN_CJK.values())
                 - wiki_schema.V2_SECTION_MIN_CJK["怎么实现的"]
                 + wiki_schema.V2_DEEP_IMPL_CJK)
        self.assertGreater(pg_features.BUDGET["D"]["words"], floor)

    def test_H3_下限对上契约(self):
        self.assertGreaterEqual(pg_features.BUDGET["S"]["h3"], wiki_schema.V2_MIN_H3)
        self.assertGreaterEqual(pg_features.BUDGET["D"]["h3"], wiki_schema.V2_DEEP_H3)

    def test_图密度有依据(self):
        """不按配额，按机制形状。但要防两个极端：

        - 全篇没图：说明这一页根本没被认真想过（232 条里没有一条真的不需要图，
          连「建表与列定义」都需要画 pg_attribute 的行结构与跨层调用）
        - 每页都 8 图以上：说明在凑数
        """
        plan = __import__("pg_fig_plan").FIG_PLAN
        total_figs = sum(len(v) for v in plan.values())
        n = len(plan)
        avg = total_figs / n
        self.assertGreater(avg, 2.5, f"平均 {avg:.1f} 图/条，太少")
        self.assertLess(avg, 6.0, f"平均 {avg:.1f} 图/条，太多")
        # 一条都不许为 0：每一条机制都有至少一处「文字说不清」的地方
        zero = [k for k, v in plan.items() if not v]
        self.assertEqual(zero, [], f"这些特性一张图都没有：{zero}")

    def test_深页预算高于标准页(self):
        self.assertGreater(pg_features.BUDGET["D"]["words"], pg_features.BUDGET["S"]["words"])

    def test_每页均值达到_v2_标准(self):
        t = pg_features.totals()
        self.assertGreaterEqual(t["words_lo"] // t["pages"], wiki_schema.V2_MIN_CJK)


class TestCoverage(unittest.TestCase):
    def _text(self):
        return " ".join(f"{f} {c}" for _, f, c, _, _ in _all_feats())

    def test_涵盖客户端工具(self):
        for kw in ("psql", "pg_dump", "pgbench", "initdb"):
            with self.subTest(kw=kw):
                self.assertIn(kw, self._text())

    def test_涵盖_contrib(self):
        for kw in ("postgres_fdw", "pg_stat_statements", "pgcrypto", "amcheck"):
            with self.subTest(kw=kw):
                self.assertIn(kw, self._text())

    def test_涵盖过程语言(self):
        self.assertIn("PL/pgSQL", self._text())

    def test_涵盖类型主干(self):
        for kw in ("整数", "时间戳", "数组", "JSONB", "全文检索"):
            with self.subTest(kw=kw):
                self.assertIn(kw, self._text())

    def test_涵盖运维与协议(self):
        for kw in ("VACUUM", "ANALYZE", "autovacuum", "扩展查询协议"):
            with self.subTest(kw=kw):
                self.assertIn(kw, self._text())


class TestNoFileLevelPages(unittest.TestCase):
    """这些名字出现就说明又滑回「把实现细节当特性」了。"""

    BANNED = [
        "连接串与 service", "64 位兼容", ".pgpass", "字符编码处理",
        "错误消息解析", "tab 补全", "连接池代理",
        "排序基元", "等待事件集", "WAL 描述器", "rmgr 分派",
        "to_char", "简短往返",  # 这两条应是「格式化函数」的内部细节
    ]

    def test_没有文件级细节页(self):
        names = [f for _, f, _, _, _ in _all_feats()]
        for bad in self.BANNED:
            with self.subTest(bad=bad):
                hit = [n for n in names if bad in n]
                self.assertEqual(hit, [], f"「{bad}」不该单独成页")


class TestFigPlanCompleteness(unittest.TestCase):
    """图清单必须覆盖每条特性，且每张图都说得清「解决什么卡点」。"""

    def setUp(self):
        self.plan = __import__("pg_fig_plan").FIG_PLAN
        self.feats = [f for _, items in pg_features.LAYERS for f, _, _, _ in items]

    def test_每条特性都有图决策(self):
        """0 图也是一条决策，不能漏。漏掉的会在写作时临时想「要不要配图」。"""
        missing = [f for f in self.feats if f not in self.plan]
        self.assertEqual(missing, [], f"这些特性没做图规划：{missing}")

    def test_没有多余的键(self):
        """键写错了名字不会报错，只会静默失效。"""
        extra = [k for k in self.plan if k not in self.feats]
        self.assertEqual(extra, [], f"图规划里有多余的键（特性名写错）：{extra}")

    def test_骨架名合法(self):
        """骨架必须来自 schema 的九种，且中文名存在。

        骨架不是画风，是「解决哪种卡点」的分类。用了一个 schema 不认识的
        骨架，html 模板就不存在，页面上会是一个空 iframe。
        """
        allowed = set(wiki_schema.VIZ_KINDS)
        for feat, figs in self.plan.items():
            for kind, title, why in figs:
                with self.subTest(feature=feat, fig=title):
                    self.assertIn(kind, allowed, f"{feat}: 未知骨架 {kind}")
                    self.assertIn(kind, wiki_schema.VIZ_KIND_NAMES,
                                  f"{kind} 缺中文名")

    def test_每张图都有标题和理由(self):
        """理由要够长、要以「为什么需要看」而非「画了什么」开头。

        **不查关键词**。我试过用「否则/不看/不知道」这类因果标记去判，
        结果把「读页 → 逐槽判可见 → 输出可见行」这种本身就很具体的理由也判红——
        那种正则只是在惩罚用箭头写流程的写法，不是在判质量。
        质量靠人审，测试只守住「非空、够长、不以画面描述开头」这三条底线。
        """
        for feat, figs in self.plan.items():
            for kind, title, why in figs:
                with self.subTest(feature=feat, fig=title):
                    self.assertGreaterEqual(len(title), 5, f"{feat}: 标题太短")
                    self.assertGreaterEqual(len(why), 14, f"{feat}: 理由太短 —— {why}")

    def test_理由写的是卡点不是画面(self):
        """「展示页头结构」不合格——读者不知道自己为什么需要看。"""
        bad_openers = ("展示", "显示", "呈现", "描绘", "介绍")
        for feat, figs in self.plan.items():
            for kind, title, why in figs:
                with self.subTest(feature=feat, fig=title):
                    head = why[:6]
                    self.assertFalse(any(head.startswith(b) for b in bad_openers),
                                     f"{feat}: 理由开头是「{head}」，应写解决什么卡点")

    def test_零图特性不存在(self):
        """每条机制都有至少一处文字说不清的地方。

        上一版我列了 62 条「不需要图」——那是错的。连「建表与列定义」都需要
        画 pg_attribute 的行结构与 CREATE TABLE 的跨层调用。
        """
        zero = [f for f, v in self.plan.items() if not v]
        self.assertEqual(zero, [], f"这些特性没配图：{zero}")

    def test_骨架分布合理(self):
        """九种骨架都得用上——只用一两种说明图规划的思路单一。"""
        from collections import Counter
        c = Counter(k for v in self.plan.values() for k, _, _ in v)
        expected = ("struct-layout", "space-scale", "graph-relate", "step-machine",
                    "state-diff", "flow-chart", "sequence-diagram", "tree-ops", "arch-layers")
        for kind in expected:
            with self.subTest(kind=kind):
                self.assertGreater(c[kind], 5, f"{kind} 只用了 {c[kind]} 次")

    def test_骨架必须是_schema_允许的九种(self):
        allowed = set(wiki_schema.VIZ_KINDS)
        for feat, figs in self.plan.items():
            for kind, _, _ in figs:
                with self.subTest(feature=feat):
                    self.assertIn(kind, allowed, f"{feat}: {kind} 不在 VIZ_KINDS 里")

    def test_同一特性内不重复用同一骨架(self):
        for feat, figs in self.plan.items():
            kinds = [k for k, _, _ in figs]
            with self.subTest(feature=feat):
                self.assertEqual(len(kinds), len(set(kinds)),
                                 f"{feat}: 同一骨架用了两次：{kinds}")

    def test_骨架分布合理(self):
        """四种骨架都得用上——只用一两种说明图规划的思路单一。"""
        from collections import Counter
        c = Counter(k for v in self.plan.values() for k, _, _ in v)
        for kind in ("struct-layout", "space-scale", "graph-relate", "step-machine"):
            with self.subTest(kind=kind):
                self.assertGreater(c[kind], 5, f"{kind} 只用了 {c[kind]} 次")


class TestLayerSanity(unittest.TestCase):
    def test_层数合理(self):
        self.assertGreaterEqual(len(pg_features.LAYERS), 12)

    def test_每层至少_3_条(self):
        for layer, items in pg_features.LAYERS:
            with self.subTest(layer=layer):
                self.assertGreaterEqual(len(items), 3, f"{layer} 只有 {len(items)} 条")

    def test_深页占比合理(self):
        t = pg_features.totals()
        ratio = t["deep_pages"] / t["pages"]
        self.assertGreater(ratio, 0.3, f"深页 {ratio:.0%} 太少")
        self.assertLess(ratio, 0.5, f"深页 {ratio:.0%} 太多——深页是最贵的")


if __name__ == "__main__":
    unittest.main()
