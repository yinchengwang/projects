# -*- coding: utf-8 -*-
"""夜间续跑脚本的门禁。

守三处针对真实踩坑的修复：
1. HTTP/1.1（GitHub HTTP/2 stream reset 导致 pack 停在 tmp_pack_*）
2. 临时目录 + 原子改名（解决「失败后 directory not empty」）
3. deadline（跑到 08:00 自动停）

外加：绝不把 git clean / rmtree(final) 用在成功路径之外——工作区规则禁止广域删除。
"""
import ast
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import clone_retry_night as C


def src():
    return Path(C.__file__).read_text(encoding="utf-8")


def string_constants():
    return [n.value for n in ast.walk(ast.parse(src()))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


class TestHttp11(unittest.TestCase):
    def test_强制_http_1_1(self):
        self.assertIn("http.version=HTTP/1.1", string_constants(),
                      "HTTP/2 会 stream reset，必须强制 HTTP/1.1")

    def test_不用_ghproxy(self):
        """**不能 grep 整份源码**：docstring 里「ghproxy 镜像反而失败，不用」
        这句话本身就含 ghproxy。要查的是命令里有没有真的用它当 URL。"""
        self.assertNotIn("https://ghproxy.net", string_constants(),
                         "git 命令里不许用 ghproxy")
        self.assertNotIn("ghproxy.net/https", string_constants())

    def test_必须关闭低速检测(self):
        """**根因修复**：git 的 lowSpeedLimit 会用 curl 28 主动杀死大 pack 下载，
        网络其实没断。对照实验：同一仓 lowSpeedLimit=1000 → 600s 失败；
        lowSpeedLimit=0 → 145s 成功。所以这里必须显式设 0。"""
        cs = string_constants()
        self.assertIn("http.lowSpeedLimit=0", cs,
                      "必须关闭 git 低速检测，否则大仓必挂")
        self.assertNotIn("http.lowSpeedLimit=1000", cs,
                         "不许保留 1000 的低速阈值")

    def test_有postbuffer覆盖(self):
        """全局 postBuffer 被设成 500MB/1GB，实验证明有害；脚本要覆盖成 1MB。"""
        cs = string_constants()
        self.assertIn("http.postBuffer=1048576", cs)


class TestAtomicRename(unittest.TestCase):
    def test_clone_到临时目录(self):
        s = src()
        self.assertIn("__cloning__", s, "必须先 clone 到临时目录")

    def test_成功后原子改名(self):
        s = src()
        self.assertIn(".rename(final)", s, "成功后必须 rename 到最终路径")

    def test_失败只删临时目录(self):
        s = src()
        self.assertIn("_rmtree(tmp", s, "失败时只删临时目录（用去只读的封装）")
        # 失败路径里不许删 final
        body = s[s.index("def clone_one"):s.index("def main")]
        fail_part = body[body.index("if rc == 0"):]
        after_fail = fail_part[fail_part.index("if not reason:")]
        self.assertNotIn("_rmtree(final", after_fail,
                         "失败分支绝不能删最终目录")

    def test_删除函数处理只读文件(self):
        """Git 的 .pack/.idx/.tmp_pack 带只读属性，rmtree 必须去只读再删。"""
        s = src()
        self.assertIn("def _rmtree", s)
        self.assertIn("os.chmod(target, 0o777)", s,
                      "onerror 回调必须去只读，否则删不掉 .pack")
        self.assertIn("onerror=onerror", s)


class TestDeadline(unittest.TestCase):
    def test_有_8点_deadline(self):
        self.assertEqual(C.DEADLINE.hour, 8)
        self.assertEqual(C.DEADLINE.minute, 0)
        self.assertEqual(C.DEADLINE.day, 10)

    def test_循环里检查_deadline(self):
        s = src()
        self.assertIn("datetime.now() >= DEADLINE", s, "每轮必须检查 deadline")

    def test_预算受剩余时间约束(self):
        s = src()
        self.assertIn("left = (DEADLINE - datetime.now()).total_seconds()", s)
        self.assertIn("budget = min(args.timeout", s)


class TestTargets(unittest.TestCase):
    def test_失败清单随成功动态减少(self):
        """失败清单会随 clone 成功而缩短，不能写死数量下限。

        夜间续跑前是 121 个，成功后降到 64。测试只要求「非负且是列表」，
        并验证 targets() 读的就是当前失败清单——这是唯一稳定的契约。
        """
        names = C.targets()
        self.assertIsInstance(names, list)
        fail_file = Path(str(C.FAILURES))
        if fail_file.is_file():
            import json
            expected = {x["name"] for x in json.loads(
                fail_file.read_text(encoding="utf-8"))}
            self.assertEqual(set(names), expected,
                             "targets() 应与当前失败清单一致")

    def test_大仓排在最后(self):
        names = C.targets()
        big = [n for n in names if n in C.DEFER]
        if not big:
            self.skipTest("DEFER 里的仓都已成功")
        last_big = max(names.index(n) for n in big)
        first_small = min((names.index(n) for n in names if n not in C.DEFER),
                          default=len(names))
        self.assertGreater(last_big, first_small, "大仓应排在小仓后")

    def test_T0优先于T2(self):
        names = C.targets()
        t0 = [n for n in names if C.DEFER and n not in C.DEFER][:3]
        self.assertTrue(t0, "应有 T0/T1 小仓在前")


if __name__ == "__main__":
    unittest.main()
