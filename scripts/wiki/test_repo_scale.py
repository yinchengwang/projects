# -*- coding: utf-8 -*-
"""repo_scale 的行为门禁。

三条最要紧的：

1. **口径稳定**：`SOURCE_EXTS` 与 `SKIP_DIRS` 是全仓规划的权威口径。这里的用例
   用真实的小目录树钉住「哪些算、哪些不算」，避免有人随手改集合把总数改歪。
2. **行数正确**：块读+末字节判定是性能优化，容易在「文件末尾无换行」「空文件」
   「单字节文件」上算错。这三种都有用例。
3. **档位边界**：分档表是左闭右开，边界值必须落对档——否则 postgres（1,716,513 行）
   这类项目会被判到低一档，直接低估 60 页。
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import repo_scale


def _write(path, text, newline_at_end=True):
    """按需构造「末尾有/无换行」的文件。"""
    data = text if newline_at_end else text.rstrip("\n")
    with open(path, "wb") as f:
        f.write(data.encode("utf-8"))


def _mkfile(root, rel, text, newline_at_end=True):
    full = os.path.join(root, rel)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    _write(full, text, newline_at_end)
    return full


class TestCountLines(unittest.TestCase):
    def test_basic(self):
        with tempfile.TemporaryDirectory() as d:
            p = _mkfile(d, "a.c", "int a;\nint b;\n")
            self.assertEqual(repo_scale.count_lines(p), 2)

    def test_last_line_without_newline_counts(self):
        # 这是块读版本最容易错的地方：末字节不是 \n 时要补 1。
        with tempfile.TemporaryDirectory() as d:
            p = _mkfile(d, "a.c", "int a;\nint b;\n", newline_at_end=False)
            self.assertEqual(repo_scale.count_lines(p), 2)

    def test_single_line_no_newline(self):
        with tempfile.TemporaryDirectory() as d:
            p = _mkfile(d, "a.c", "x", newline_at_end=False)
            self.assertEqual(repo_scale.count_lines(p), 1)

    def test_empty_file_is_zero(self):
        with tempfile.TemporaryDirectory() as d:
            p = _mkfile(d, "a.c", "")
            self.assertEqual(repo_scale.count_lines(p), 0)

    def test_only_newlines(self):
        with tempfile.TemporaryDirectory() as d:
            p = _mkfile(d, "a.c", "\n\n\n")
            self.assertEqual(repo_scale.count_lines(p), 3)

    def test_missing_file_returns_zero_not_raise(self):
        self.assertEqual(repo_scale.count_lines("/no/such/file.c"), 0)

    def test_crlf_counts_the_same(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "a.c")
            with open(p, "wb") as f:
                f.write(b"int a;\r\nint b;\r\n")
            self.assertEqual(repo_scale.count_lines(p), 2)

    def test_large_file_spanning_blocks(self):
        # 跨块（1 MB）边界：行数不能丢。
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "big.c")
            line = b"int x = 1;\n"
            n = 200_000
            with open(p, "wb") as f:
                for _ in range(n):
                    f.write(line)
            self.assertEqual(repo_scale.count_lines(p), n)


class TestScanRepoScope(unittest.TestCase):
    """口径：哪些目录/文件计入。"""

    def _scan(self, builder):
        with tempfile.TemporaryDirectory() as d:
            builder(d)
            return repo_scale.scan_repo(d)

    def test_source_exts_counted(self):
        def build(d):
            for name in ("a.c", "b.h", "c.go", "d.rs", "e.java", "f.py", "g.ts", "h.cpp"):
                _mkfile(d, name, "x = 1;\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 8)
        self.assertEqual(info["lines"], 8)

    def test_docs_and_tests_excluded(self):
        def build(d):
            _mkfile(d, "src/a.c", "x;\n")
            _mkfile(d, "test/b.c", "x;\n")
            _mkfile(d, "tests/c.go", "x\n")
            _mkfile(d, "docs/d.py", "x=1\n")
            _mkfile(d, "examples/e.rs", "x\n")
            _mkfile(d, "vendor/f.c", "x;\n")
            _mkfile(d, "node_modules/g.js", "x\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 1, "只应剩 src/a.c")
        self.assertEqual(info["lines"], 1)

    def test_generated_code_dirs_excluded(self):
        # postgres 的 snowball（词干库）与时区库是生成代码，计入会虚高规模。
        def build(d):
            _mkfile(d, "src/real.c", "x;\n")
            _mkfile(d, "src/snowball/libstemmer/a.c", "x;\n")
            _mkfile(d, "src/timezone/b.c", "x;\n")
            _mkfile(d, "src/port/win32/c.c", "x;\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 1)

    def test_scattered_test_files_excluded(self):
        # Go/Python/Rust 的测试文件常和源码放一起。
        def build(d):
            _mkfile(d, "pkg/real.go", "x\n")
            _mkfile(d, "pkg/real_test.go", "x\n")
            _mkfile(d, "pkg/test_helper.py", "x=1\n")
            _mkfile(d, "pkg/model_spec.rb", "x\n")
            _mkfile(d, "pkg/tests.rs", "x\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 1, "只应剩 real.go")

    def test_non_source_exts_excluded(self):
        def build(d):
            _mkfile(d, "a.c", "x;\n")
            _mkfile(d, "b.md", "# doc\n")
            _mkfile(d, "c.json", "{}\n")
            _mkfile(d, "d.sql", "select 1;\n")
            _mkfile(d, "e.txt", "t\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 1)

    def test_case_insensitive_dir_match(self):
        # Windows 上目录名大小写不敏感，Test/ 与 test/ 都应剔除。
        def build(d):
            _mkfile(d, "src/a.c", "x;\n")
            _mkfile(d, "Test/b.c", "x;\n")
        info = self._scan(build)
        self.assertEqual(info["files"], 1)


class TestTierBoundaries(unittest.TestCase):
    """分档左闭右开；边界值必须落对。"""

    def test_zero_is_unknown(self):
        self.assertEqual(repo_scale.tier_for(0)["tier"], "unknown")

    def test_boundaries(self):
        cases = [
            (1,           "T0-微"),
            (29_999,      "T0-微"),
            (30_000,      "T1-小"),
            (99_999,      "T1-小"),
            (100_000,     "T2-中"),
            (249_999,     "T2-中"),
            (250_000,     "T3-大"),
            (599_999,     "T3-大"),
            (600_000,     "T4-巨"),
            (1_199_999,   "T4-巨"),
            (1_200_000,   "T5-超巨"),
            (10_000_000,  "T5-超巨"),
        ]
        for lines, want in cases:
            with self.subTest(lines=lines):
                self.assertEqual(repo_scale.tier_for(lines)["tier"], want)

    def test_postgres_lands_in_t5(self):
        # 回归防线：postgres 1,716,513 行必须落 T5（180–260 页）。
        # 若有人把 T5 门槛调高，这条会立刻红——因为那会让 postgres 被低估 60 页。
        info = repo_scale.tier_for(1_716_513)
        self.assertEqual(info["tier"], "T5-超巨")
        self.assertEqual(info["pages_min"], 180)
        self.assertEqual(info["pages_max"], 260)

    def test_pages_range_ordered(self):
        for lo, hi, name, pmin, pmax in repo_scale.TIERS:
            with self.subTest(tier=name):
                self.assertLess(pmin, pmax)


class TestExportsAreAuthoritative(unittest.TestCase):
    def test_source_exts_are_lowercase(self):
        for ext in repo_scale.SOURCE_EXTS:
            self.assertEqual(ext, ext.lower(), ext)
            self.assertTrue(ext.startswith("."), ext)

    def test_skip_dirs_are_lowercase(self):
        for name in repo_scale.SKIP_DIRS:
            self.assertEqual(name, name.lower(), name)

    def test_language_coverage(self):
        # 每个已知的主力语言至少有一个扩展名被计入，
        # 否则某个生态的项目会普遍被算成 0 行、掉进 T0。
        for ext in (".c", ".cpp", ".go", ".rs", ".java", ".py", ".ts", ".js", ".rb", ".cs"):
            self.assertIn(ext, repo_scale.SOURCE_EXTS)

    def test_skip_file_regex_matches_known_patterns(self):
        for name in ("foo_test.go", "test_util.py", "a_spec.rb", "tests.rs",
                     "x.test.js", "y.spec.ts"):
            self.assertTrue(repo_scale.SKIP_FILE_RE.search(name), name)
        for name in ("main.go", "utils.py", "lib.rs", "app.ts"):
            self.assertFalse(repo_scale.SKIP_FILE_RE.search(name), name)


if __name__ == "__main__":
    unittest.main()
