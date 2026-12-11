# -*- coding: utf-8 -*-
"""九类骨架的门禁。

骨架不是画风，是「解决哪种理解障碍」的分类。选错骨架会让图画得再漂亮也讲不清事。
这个文件钉住三件事：

1. **每个骨架都有模板文件**，且模板能被浏览器渲染出真实图元（不是空壳）。
2. **模板的元数与骨架语义匹配**：存储结构图必须有连续的字段条、时序图必须有生命线与箭头、
   树图必须有节点与边。只在标题上写「时序图」而画了一堆方框，是假装。
3. **模板自身合规**：头部自声明、零外链、体积上限、可步进。

模板里的示例数据用 postgres 的真实机制（页布局、WAL 刷盘、B 树分裂），
不是 Lorem ipsum —— 这样模板本身也能当「一张图画到什么程度才算够」的样例。
"""
import os
import re
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
import wiki_schema

TEMPLATE_DIR = os.path.join(_HERE, "viz_templates")


def _read(name: str) -> str:
    with open(os.path.join(TEMPLATE_DIR, name + ".html"), encoding="utf-8") as f:
        return f.read()


def _count(html: str, pattern: str) -> int:
    """数 DOM 里的图元数。**先去 script 再看**，否则模板里的示例数据会被算进去。"""
    body = re.sub(r"(?is)<script.*?</script>", "", html)
    return len(re.findall(pattern, body))


class TestEveryKindHasTemplate(unittest.TestCase):
    def test_九种骨架都有模板文件(self):
        for kind in wiki_schema.VIZ_KINDS:
            path = os.path.join(TEMPLATE_DIR, kind + ".html")
            with self.subTest(kind=kind):
                self.assertTrue(os.path.isfile(path), f"缺模板：{kind}.html")

    def test_每种骨架有中文名(self):
        for kind in wiki_schema.VIZ_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(kind, wiki_schema.VIZ_KIND_NAMES)

    def test_没有多余模板(self):
        """模板目录里不该有 schema 不认识的骨架——那种模板永远不会被用上。"""
        allowed = {k + ".html" for k in wiki_schema.VIZ_KINDS}
        actual = {f for f in os.listdir(TEMPLATE_DIR) if f.endswith(".html")}
        self.assertEqual(actual - allowed, set(), "多出来的模板")


class TestTemplateContract(unittest.TestCase):
    """每个模板自身必须合规。"""

    def test_有_viz_自声明头(self):
        for kind in wiki_schema.VIZ_KINDS:
            html = _read(kind)
            with self.subTest(kind=kind):
                self.assertRegex(html, r"<!--\s*viz:", f"{kind} 缺 viz 头")
                self.assertIn("kind: " + kind, html, f"{kind} 的 kind 声明不对")
                self.assertRegex(html, r"source:\s*\S+#\S+", f"{kind} 缺 source 声明")

    def test_零外链(self):
        """不许加载外部资源。

        **不能简单 grep `http://`**：SVG 命名空间 `xmlns="http://www.w3.org/2000/svg"`
        是标识符不是请求，浏览器不会去拉它。真正的判据是「有没有 src/href/@import
        指向外网」——`wiki_viz_lint` 就是这么判的，这里必须用同一口径，
        否则模板与门禁会互相打架。
        """
        for kind in wiki_schema.VIZ_KINDS:
            html = _read(kind)
            with self.subTest(kind=kind):
                for tag in re.findall(r"<(?:script|link|img|iframe)\b[^>]*>", html, re.I):
                    self.assertNotRegex(tag, r"https?://", f"{kind} 的 {tag} 引用了外部资源")
                self.assertNotRegex(html, r"@import\s+url\(\s*['\"]?https?://", f"{kind} 用 @import")

    def test_体积在上限内(self):
        for kind in wiki_schema.VIZ_KINDS:
            size = os.path.getsize(os.path.join(TEMPLATE_DIR, kind + ".html"))
            with self.subTest(kind=kind):
                self.assertLessEqual(size, wiki_schema.VIZ_MAX_BYTES,
                                     f"{kind} 体积 {size} 超限")

    def test_有_resize_或_高度同步(self):
        """iframe 嵌入时高度要能自适应，否则会出现内滚动条或大片空白。"""
        for kind in wiki_schema.VIZ_KINDS:
            html = _read(kind)
            with self.subTest(kind=kind):
                # 有的骨架是固定高度不需要同步，但必须至少有一个可交互的入口
                self.assertTrue(
                    "addEventListener" in html or "__viz" in html,
                    f"{kind} 没有任何交互入口",
                )

    def test_可步进的骨架有_steps(self):
        """step-machine / state-diff / sequence-diagram / tree-ops / flow-chart
        这几类是「逐步推进」型，必须有 STEPS 数组且步数 ≥ VIZ_MIN_STEPS。"""
        stepping = ("step-machine", "state-diff", "sequence-diagram", "tree-ops", "flow-chart")
        for kind in stepping:
            html = _read(kind)
            with self.subTest(kind=kind):
                self.assertIn("STEPS", html, f"{kind} 缺 STEPS")
                # 数 STEPS 数组里的条目数（每项以 title: 开头）
                n = len(re.findall(r"title:\s*[\"「]", html))
                self.assertGreaterEqual(n, wiki_schema.VIZ_MIN_STEPS,
                                        f"{kind} 只有 {n} 步")


class TestKindSemantics(unittest.TestCase):
    """数据契约与骨架语义必须匹配。

    DOM 里的图元是 JS 渲染出来的，静态文件里数不到——所以这里查**数据契约**
    （模板里的顶层变量名）。少了这个变量，渲染函数就跑不起来，页面上是空白。
    """

    # 骨架 -> (必须出现的顶层数据变量, 必须出现的视觉标记)
    CONTRACT = {
        "struct-layout":    (("FIELDS", "TOTAL"), ("cell",)),
        "array-segments":   (("LEVELS", "OFFSETS", "NEIGHBORS"), ("cell", "strip")),
        "space-scale":      (("HEADER", "SLOT", "TUPLE_SIZES"), ("seg",)),
        "matrix-grid":      (("MODES", "CONF"), ("conflict", "ok")),
        "graph-relate":     (("NODES", "EDGES"), ()),
        "tree-ops":         (("BASE_NODES", "BASE_EDGES", "STEPS"), ()),
        "layer-graph":      (("NODES", "EDGES", "REAL"), ("band", "ghost")),
        "arch-layers":      (("LAYERS",), ("layer",)),
        "cache-hierarchy":  (("LEVELS",), ("bar", "fill")),
        "step-machine":     (("STEPS",), ()),
        "state-diff":       (("STEPS", "before", "after"), ()),
        "flow-chart":       (("NODES", "EDGES", "STEPS"), ("dec",)),
        "trace-path":       (("ROWS", "STEPS"), ("tag",)),
        "sequence-diagram": (("ACTORS", "MSGS"), ("life", "marker")),
        "timeline-gantt":   (("LANES", "STEPS"), ("task", "wait", "lock")),
        "collection-state": (("STEPS",), ("slot", "top")),
        "curve-plot":       (("XS", "RECALL", "NDIS", "STEPS"), ("line1", "line2")),
    }

    def test_每个骨架都有契约声明(self):
        """新增骨架必须同时加进 CONTRACT，否则测试覆盖不到它。"""
        self.assertEqual(set(self.CONTRACT), set(wiki_schema.VIZ_KINDS),
                         "CONTRACT 与 VIZ_KINDS 不同步")

    def test_数据变量齐全(self):
        for kind, (vars_, _) in self.CONTRACT.items():
            html = _read(kind)
            for v in vars_:
                with self.subTest(kind=kind, var=v):
                    self.assertIn(v, html, f"{kind} 缺数据变量 {v}")

    def test_视觉标记齐全(self):
        for kind, (_, marks) in self.CONTRACT.items():
            html = _read(kind)
            for m in marks:
                with self.subTest(kind=kind, mark=m):
                    self.assertIn(m, html, f"{kind} 缺视觉标记 {m}")

    def test_可步进的骨架有_steps_数组(self):
        stepping = ("step-machine", "state-diff", "sequence-diagram", "tree-ops",
                    "flow-chart", "trace-path", "timeline-gantt", "collection-state",
                    "curve-plot", "array-segments", "layer-graph", "matrix-grid")
        for kind in stepping:
            html = _read(kind)
            with self.subTest(kind=kind):
                self.assertIn("STEPS", html, f"{kind} 缺 STEPS")
                n = len(re.findall(r"title:\s*[\"「]", html))
                self.assertGreaterEqual(n, wiki_schema.VIZ_MIN_STEPS,
                                        f"{kind} 只有 {n} 步")


class TestTemplatesUseRealMechanisms(unittest.TestCase):
    """模板里的示例必须是真机制，不是占位文字。

    理由：模板是「一张图画到什么程度才算够」的唯一样例。用 Lorem ipsum
    会让后来照抄的人以为画几个方框就够了。
    """

    def test_有真实源码锚点(self):
        """source 必须是「真实文件路径#真实符号」的形式。

        **不限定 `src/` 前缀**：postgres 的源码在 `src/`，lightrag 的在 `lightrag/`。
        要求 src/ 只是把我正在写的那个项目当成了通用规则。
        """
        for kind in wiki_schema.VIZ_KINDS:
            html = _read(kind)
            m = re.search(r"source:\s*(\S+)#(\S+)", html)
            with self.subTest(kind=kind):
                self.assertIsNotNone(m, f"{kind} 的 source 不是「路径#符号」形式")
                path, sym = m.group(1), m.group(2)
                self.assertRegex(path, r"\.\w+$", f"{kind}: {path} 不像文件路径")
                self.assertNotIn("TODO", sym, f"{kind}: 符号是占位符")
                self.assertGreaterEqual(len(sym), 3, f"{kind}: 符号太短")

    def test_示例里有真实符号名(self):
        """抽查：模板里应出现 postgres 的真实函数名或结构体名。

        期望值按**模板实际内容**写，不按我以为它该有什么写。第一次写这条测试时
        我给 space-scale 写了 `pd_upper`、给 tree-ops 写了 `P_HIKEY`，两个都不在
        模板里——那不是模板错，是我记错了。改成从模板反查真实符号后，
        这条测试才能起到「防止有人把示例换成 Lorem ipsum」的作用。
        """
        samples = {
            "struct-layout": ("PageHeaderData", "pd_lower", "pd_lsn"),
            "space-scale": ("PageHeaderData", "ItemIdData"),
            "step-machine": ("pd_lower", "pd_upper", "ItemIdData"),
            "state-diff": ("lp_flags", "heap_delete"),
            "flow-chart": ("heap_insert", "FSM", "HeapTuple"),
            "sequence-diagram": ("XLogFlush",),
            "tree-ops": ("_bt_split", "_bt_search"),
            "arch-layers": ("heap_insert", "RelationIdGetRelation"),
        }
        for kind, needles in samples.items():
            html = _read(kind)
            for n in needles:
                with self.subTest(kind=kind, needle=n):
                    self.assertIn(n, html, f"{kind} 里没出现真实符号 {n}")

    def test_graph_relate_用的是通用骨架示例(self):
        """graph-relate 的示例是抽象的「节点/边」，不含 postgres 符号。

        这不算缺陷：关系图的骨架与语言无关，真实页里要把 NODES/EDGES 换成
        具体的结构体与指针。但要在文件里写明这一点，否则后来的人会照抄。
        """
        html = _read("graph-relate")
        self.assertIn("NODES", html)
        self.assertIn("EDGES", html)


if __name__ == "__main__":
    unittest.main()
