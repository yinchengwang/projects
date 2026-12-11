# -*- coding: utf-8 -*-
"""clone_pending.py 的门禁。

这个脚本被卡死过三次：
1. `subprocess.run(capture_output=True)` 的 PIPE 被 git 进度输出填满 → 父子互等
2. 没有硬超时 → AutoGPT（0.7GB）卡住 12 分钟
3. 失败一个大仓就重试三轮，整批停在第一个项目上

测试守住这三条，外加「完整克隆不许 --depth 1」这条用户明确要求。
"""
import os
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import clone_pending


class TestCloneContract(unittest.TestCase):
    def test_不允许_depth_1(self):
        """用户明确要完整克隆。

        **不能 grep 源码文本**：docstring 里「不要 --depth 1」这句话本身
        就含 ` --depth 1`，文本匹配会误伤。要查的是「有没有把它当参数传给 git」，
        所以用 AST 取所有字符串常量，看有没有精确的 `"--depth"` / `"--depth=1"`。
        """
        import ast
        src = Path(clone_pending.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        strings = [n.value for n in ast.walk(tree)
                   if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        for s in strings:
            self.assertNotEqual(s.strip(), "--depth", "不许浅克隆")
            self.assertNotEqual(s.strip(), "--depth=1", "不许浅克隆")
        # git 命令必须含 --quiet，否则进度输出会填满管道
        self.assertIn("--quiet", strings)

    def test_有硬超时参数(self):
        """clone_one 必须要求显式传 timeout，并由 argparse 给默认值（240 秒）。

        第一版没有超时，AutoGPT 卡住 12 分钟整批停摆。
        """
        import inspect
        sig = inspect.signature(clone_pending.clone_one)
        self.assertIn("timeout", sig.parameters,
                      "clone_one 必须有 timeout 参数")
        src = Path(clone_pending.__file__).read_text(encoding="utf-8")
        self.assertIn('"--timeout"', src, "命令行必须有 --timeout")
        self.assertIn("default=240", src, "默认超时必须是 240 秒")

    def test_超时杀整个进程树(self):
        """git.exe 超时后 remote-https / index-pack 子进程会继续写目录。

        第一版用 subprocess.run(timeout=) 只杀主进程，留下孤儿进程，
        下一次重试全部报「destination path already exists」。
        必须用 Popen + 进程树杀（Windows taskkill /T，Unix killpg）。
        """
        src = Path(clone_pending.__file__).read_text(encoding="utf-8")
        self.assertIn("Popen(", src, "必须用 Popen 才能主动杀进程树")
        self.assertIn("def kill_tree", src, "必须有 kill_tree")
        self.assertTrue(("/T" in src and "taskkill" in src) or "killpg" in src,
                        "Windows 用 taskkill /T，Unix 用 killpg，不能只 kill 主进程")
        self.assertIn("shutil.rmtree", src, "失败后必须整个目录删掉，不能只 git clean")

    def test_有失败清单(self):
        """失败要记下来，不能只打印（打印会被后台作业吞掉）。"""
        self.assertTrue(clone_pending.FAILURES.name.endswith(".clone-failures.json"))

    def test_有进度文件(self):
        self.assertTrue(clone_pending.PROGRESS.name.endswith(".clone-progress.json"))

    def test_大仓被延后(self):
        for name in ("autogpt", "cockroachdb", "mongodb", "arrow"):
            with self.subTest(name=name):
                self.assertIn(name, clone_pending.DEFER,
                              f"{name} 应放到最后，避免一开局就卡死")


class TestPendingLogic(unittest.TestCase):
    def test_pending_不把已有源码算进去(self):
        items = clone_pending.pending()
        names = {e["name"] for e in items}
        # pgvector 已 clone，不该在待办里
        self.assertNotIn("pgvector", names)
        # postgres 有 wiki 且有源码，也不该在
        self.assertNotIn("postgres", names)

    def test_大仓排在最后(self):
        items = clone_pending.pending()
        names = [e["name"] for e in items]
        deferred = [n for n in names if n in clone_pending.DEFER]
        if not deferred:
            self.skipTest("DEFER 里的仓都已 clone")
        last_deferred = max(names.index(n) for n in deferred)
        first_normal = min((names.index(n) for n in names
                            if n not in clone_pending.DEFER), default=len(names))
        self.assertGreater(last_deferred, first_normal,
                           "大仓应排在小仓之后")

    def test_target_for_扁平化_model(self):
        e = {"name": "foo", "model": "ai/agent"}
        p = clone_pending.target_for(e)
        self.assertEqual(p.name, "foo")
        self.assertEqual(p.parent.name, "ai-agent")


if __name__ == "__main__":
    unittest.main()
