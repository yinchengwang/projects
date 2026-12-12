# -*- coding: utf-8 -*-
"""`wiki_repo_roots` 的回归测试。

这个模块存在的唯一理由：`wiki_refs` 要求 refs 的 path 落在 `--repo-root` 之内，
而跨仓项目的两条 refs 分属两个仓、没有单一仓能做根。测试锁住「哪个 slug 用哪个根」，
免得以后有人把 `agents` 的根改回 `agents` 仓，让 `swarm/...` 那三条 refs 报不存在。
"""
import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)

import repo_index
import wiki_repo_roots as R


class TestOverrideNames(unittest.TestCase):
    def test_目录名与仓名不同形的都能解析(self):
        for slug, repo_name in R.ROOT_OVERRIDE.items():
            with self.subTest(slug=slug):
                root = R.root_for(slug)
                self.assertIsNotNone(root, "%s 应有源码根" % slug)
                self.assertTrue(os.path.isdir(str(root)), "%s 的根必须是目录" % slug)
                # 根目录名应与登记的仓名一致（大小写不敏感，Windows 上无所谓）
                self.assertEqual(os.path.basename(str(root)).lower(), repo_name.lower())

    def test_同形项目走默认路径(self):
        root = R.root_for("pgvector")
        self.assertIsNotNone(root)
        self.assertEqual(os.path.basename(str(root)), "pgvector")


class TestParentOverride(unittest.TestCase):
    def test_agents_的根是父目录而不是自己(self):
        root = R.root_for("agents")
        own = repo_index.path_for("agents")
        self.assertIsNotNone(root)
        self.assertIsNotNone(own)
        self.assertEqual(str(root), str(own.parent))
        self.assertNotEqual(str(root), str(own))

    def test_agents_根下两个仓都能找到(self):
        root = str(R.root_for("agents"))
        self.assertTrue(os.path.isfile(os.path.join(root, "swarm", "swarm", "types.py")))
        self.assertTrue(os.path.isfile(os.path.join(root, "agents", "samples", "python",
                                                    "production-reference", "src", "agent.py")))


class TestUnknown(unittest.TestCase):
    def test_不存在的仓返回_None(self):
        self.assertIsNone(R.root_for("__no_such_repo__"))

    def test_default_repo_生效(self):
        # slug 自身不认识，但给了真实仓名
        root = R.root_for("__no_such_repo__", default_repo="pgvector")
        self.assertIsNotNone(root)
        self.assertEqual(os.path.basename(str(root)), "pgvector")

    def test_override_优先于_default_repo(self):
        root = R.root_for("pg_cron", default_repo="pgvector")
        self.assertEqual(os.path.basename(str(root)), "pg-cron")


if __name__ == "__main__":
    unittest.main()
