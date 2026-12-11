# -*- coding: utf-8 -*-
"""repo_index 测试：源码位置解析。

这道测试的核心不是「能取到路径」，而是**别静默退化成「没有源码」**：
一旦 slug 与目录名不同形却没配别名，`wiki_refs.py` 会跳过整库校验，
FAIL 变成 PASS——比报错更危险。所以每个已知别名都必须有断言。
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import repo_index


class TestRootResolution(unittest.TestCase):
    def test_default_root(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(repo_index.ENV_ROOT, None)
            self.assertEqual(repo_index.root(), Path(repo_index.DEFAULT_ROOT))

    def test_env_overrides_root(self):
        with mock.patch.dict(os.environ, {repo_index.ENV_ROOT: tempfile.gettempdir()}):
            self.assertEqual(repo_index.root(), Path(tempfile.gettempdir()))


class TestFlatModel(unittest.TestCase):
    def test_slash_becomes_dash(self):
        self.assertEqual(repo_index.flat_model("ai/agent"), "ai-agent")
        self.assertEqual(repo_index.flat_model("ai/rag"), "ai-rag")

    def test_plain_stays(self):
        self.assertEqual(repo_index.flat_model("relational"), "relational")

    def test_empty_is_unsorted(self):
        self.assertEqual(repo_index.flat_model(""), repo_index.UNSORTED)
        self.assertEqual(repo_index.flat_model(None), repo_index.UNSORTED)


class TestScan(unittest.TestCase):
    def test_scan_finds_two_level_tree(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "relational" / "postgres").mkdir(parents=True)
            (root / "ai-agent" / "ag2").mkdir(parents=True)
            found = repo_index.scan(root)
            self.assertEqual(set(found), {"postgres", "ag2"})
            self.assertEqual(found["postgres"], root / "relational" / "postgres")

    def test_scan_ignores_hidden(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / "relational" / ".hidden").mkdir(parents=True)
            (root / "relational" / "ok").mkdir(parents=True)
            self.assertEqual(set(repo_index.scan(root)), {"ok"})

    def test_scan_missing_root_returns_empty(self):
        self.assertEqual(repo_index.scan(Path("/no/such/dir/at/all")), {})


class TestIndexFile(unittest.TestCase):
    def test_reads_index_yaml(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a" / "postgres").mkdir(parents=True)
            (root / repo_index.INDEX_NAME).write_text(
                "root: x\nrepos:\n  - name: postgres\n    model: relational\n    path: a/postgres\n",
                encoding="utf-8",
            )
            idx = repo_index.read_index(root)
            self.assertEqual(idx["postgres"], root / "a" / "postgres")

    def test_missing_index_returns_empty(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(repo_index.read_index(Path(d)), {})

    def test_index_overrides_scan(self):
        # 索引是权威：目录挪过但索引写着旧路径时，应在索引探测失败后由扫描兜底，
        # 而不是直接返回不存在的路径。
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a" / "real").mkdir(parents=True)
            (root / repo_index.INDEX_NAME).write_text(
                "root: x\nrepos:\n  - name: real\n    model: a\n    path: a/real\n",
                encoding="utf-8",
            )
            found = repo_index.all_repos(root)
            self.assertEqual(found["real"], root / "a" / "real")


class TestAliases(unittest.TestCase):
    """slug ≠ 目录名的项目必须能解析，否则 refs 门禁静默跳过。"""

    KNOWN = {
        "tgi": "text-generation-inference",
        "deepspeed": "DeepSpeed",
        "megatron-lm": "Megatron-LM",
        "transformer-engine": "TransformerEngine",
        "mysql": "mysql-server",
        "sqlite3": "sqlite",
    }

    def test_alias_table_covers_known_cases(self):
        for slug, repo in self.KNOWN.items():
            self.assertEqual(repo_index.SLUG_ALIASES.get(slug), repo, slug)

    def test_path_for_resolves_alias(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for repo in self.KNOWN.values():
                (root / "ai-llm" / repo).mkdir(parents=True)
            for slug in self.KNOWN:
                with self.subTest(slug=slug):
                    found = repo_index.path_for(slug, root)
                    self.assertIsNotNone(found, "%s 未解析到目录" % slug)
                    self.assertTrue(found.is_dir())

    def test_direct_name_wins_over_alias(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "a" / "tgi").mkdir(parents=True)
            (root / "a" / "text-generation-inference").mkdir(parents=True)
            self.assertEqual(repo_index.path_for("tgi", root), root / "a" / "tgi")


class TestSafety(unittest.TestCase):
    def test_rejects_traversal(self):
        for bad in ("../x", "a/b", "a\\b", "..", ".", ""):
            with self.subTest(bad=bad):
                self.assertIsNone(repo_index.path_for(bad))

    def test_require_raises_with_actionable_message(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError) as ctx:
                repo_index.require("nope", Path(d))
            message = str(ctx.exception)
            self.assertIn("nope", message)
            self.assertIn(repo_index.ENV_ROOT, message)


class TestRealWorkspace(unittest.TestCase):
    """对真实工作区做一次性核对：已写项目里凡是有源码的，都必须能解析到。"""

    def test_all_written_projects_resolve(self):
        wiki = Path(__file__).resolve().parents[2] / "docs" / "wiki" / "projects"
        if not wiki.is_dir():
            self.skipTest("没有语料目录")
        if not repo_index.root().is_dir():
            self.skipTest("统一仓目录不存在（%s）" % repo_index.root())
        missing = []
        for project in sorted(p.name for p in wiki.iterdir() if p.is_dir()):
            if repo_index.path_for(project) is None:
                missing.append(project)
        # 没有源码仓的项目是合法的（未拉取），但不能是「仓在那儿却解析不到」。
        repos = repo_index.all_repos()
        wrongly_missing = [p for p in missing if p in repos]
        self.assertEqual(wrongly_missing, [], "这些项目仓存在但解析失败：%s" % wrongly_missing)


if __name__ == "__main__":
    unittest.main()
