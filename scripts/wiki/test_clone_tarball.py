# -*- coding: utf-8 -*-
"""clone_tarball.py 的门禁。

背景（2026-12-10 实测，同一仓 apache/druid 434MB）：
- full clone + HTTP/1.1 + lowSpeedLimit=0 → 1061s early EOF / curl 56 Connection reset
- codeload tarball                        → 198s 成功，59.2MB gz → 232MB / 16,818 文件

网络对 git 的 sideband 长连接极不友好，但对单个 HTTP GET 没问题。
所以 tarball 是最后一档兜底，不是第一选择。
"""
import ast
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import clone_tarball as T


def src():
    return Path(T.__file__).read_text(encoding="utf-8")


class TestTarballContract(unittest.TestCase):
    def test_用_codeload_不用_ghproxy(self):
        cs = [n.value for n in ast.walk(ast.parse(src()))
              if isinstance(n, ast.Constant) and isinstance(n.value, str)]
        self.assertTrue(any("codeload.github.com" in s for s in cs),
                        "必须用 codeload（GitHub 官方 tarball 端点）")
        self.assertFalse(any("ghproxy" in s and s.startswith("http") for s in cs),
                         "ghproxy 实测不可用")

    def test_不用_git_命令下载(self):
        """git 的 sideband 长连接是 early EOF 的根源，tarball 路径不许再走 git clone。"""
        s = src()
        self.assertNotIn('"clone"', s, "tarball 脚本不许调 git clone")

    def test_标记_source_unpinned(self):
        """没有 .git 历史，必须留下取源记录，供 wiki 标 source-unpinned。"""
        s = src()
        self.assertIn(".wiki-source.json", s)
        self.assertIn("source_unpinned", s)
        self.assertIn("codeload-tarball", s)

    def test_用_python_tarfile_解压(self):
        """Windows 的 tar.exe 对含特殊字符的文件名会报 Invalid argument，
        实测 druid 的 publications/*.bib 就解压失败。必须用 Python tarfile。"""
        s = src()
        self.assertIn("tarfile.open", s)
        self.assertNotIn('"tar", "-x', s)

    def test_去掉顶层目录(self):
        """codeload 的 tarball 顶层是 <repo>-<branch>/，解压后要去掉。"""
        s = src()
        self.assertIn("top = members[0].name.split", s)
        self.assertIn("rel = m.name[len(top) + 1:]", s)

    def test_查API拿默认分支(self):
        """不能假设只有 main/master：apache/cassandra 是 trunk，硬编码会 404。"""
        s = src()
        self.assertIn("def _default_branch", s)
        self.assertIn("api.github.com/repos/", s)
        self.assertIn('data.get("default_branch")', s)

    def test_API失败退回main_master(self):
        s = src()
        self.assertIn('for b in ("main", "master")', s)

    def test_大仓排最后(self):
        names = T.targets()
        big = [n for n in names if n in T.DEFER]
        if not big:
            self.skipTest("DEFER 里的仓都已完成")
        last_big = max(names.index(n) for n in big)
        first_small = min((names.index(n) for n in names if n not in T.DEFER),
                          default=len(names))
        self.assertGreater(last_big, first_small, "大仓应排在后面")

    def test_已存在正常工作树就跳过(self):
        s = src()
        self.assertIn('return True, "already present"', s)


class TestTarballPaths(unittest.TestCase):
    def test_owner_repo_解析(self):
        self.assertEqual(T._owner_repo("https://github.com/apache/druid"),
                         ("apache", "druid"))
        self.assertEqual(T._owner_repo("https://github.com/apache/druid.git"),
                         ("apache", "druid"))
        self.assertEqual(T._owner_repo("https://github.com/apache/druid/"),
                         ("apache", "druid"))

    def test_final_path_扁平化(self):
        p = T.final_path("druid")
        self.assertEqual(p.name, "druid")
        self.assertNotIn("/", p.parent.name)


if __name__ == "__main__":
    unittest.main()
