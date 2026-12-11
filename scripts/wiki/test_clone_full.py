# -*- coding: utf-8 -*-
"""clone_full.py 的门禁。

用户明确要求：**必须有 .git 历史**，不接受 tarball 快照。
本文件的测试就是守住这条 —— 任何让人误以为「拿到源码就等于拿到仓库」的
降载手段都要被拦住。

降载只允许动「传输量」，不允许动「历史完整性」：
- stage1 `--filter=blob:none`：历史树与 commit 全在，blob 按需取 ✓
- stage2 `+ --single-branch`：只拉默认分支历史 ✓
- stage3 `--shallow-since`：真丢历史，默认禁用，必须显式 --allow-shallow ✗
"""
import ast
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import clone_full as C


def src():
    return Path(C.__file__).read_text(encoding="utf-8")


def strings():
    return [n.value for n in ast.walk(ast.parse(src()))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)]


class TestHistoryContract(unittest.TestCase):
    def test_验收必须检查_git_历史(self):
        """clone 成功不算成功，必须验证 .git 存在且 commit 数 >= 1。"""
        s = src()
        self.assertIn("has_git = (tmp / \".git\").is_dir()", s)
        self.assertIn("rev-list\", \"--count\", \"HEAD\"", s)
        self.assertIn("commits < 1", s, "commit 数为 0 必须判失败")

    def test_没有历史就删除并报错(self):
        s = src()
        self.assertIn('"no git history (has_git=%s commits=%s)"', s)

    def test_shallow默认禁用(self):
        """stage3 会真丢历史，必须显式开关。"""
        s = src()
        self.assertIn("--allow-shallow", s)
        self.assertIn("max_stage = 2 if not args.allow_shallow else 3", s)

    def test_不用tarball(self):
        """tarball 已被用户否决（无 .git），这个脚本不许出现 codeload。"""
        cs = strings()
        self.assertFalse(any("codeload.github.com" in x for x in cs),
                         "不许用 codeload tarball")
        self.assertNotIn("tarfile", src(), "不许解压归档冒充仓库")

    def test_stage1是blob_none(self):
        """partial clone 保留全部 commit 与树，只是 blob 按需取——历史完整。"""
        self.assertEqual(C.STAGES[1]["args"], ["--filter=blob:none"])

    def test_stage2加单分支(self):
        self.assertEqual(C.STAGES[2]["args"], ["--filter=blob:none", "--single-branch"])

    def test_保留lowSpeedLimit0修复(self):
        """大 pack 的低速间隙会让 git 主动 abort，这个修复不能丢。"""
        cs = strings()
        self.assertIn("http.lowSpeedLimit=0", cs)
        self.assertIn("http.version=HTTP/1.1", cs)

    def test_唯一临时目录(self):
        s = src()
        self.assertIn("__cloning__.%d.%s", s)
        self.assertIn("uuid.uuid4().hex[:8]", s)

    def test_去只读再删(self):
        s = src()
        self.assertIn("os.chmod(target, 0o777)", s)
        self.assertIn("onerror=onerror", s)


class TestStages(unittest.TestCase):
    def test_三阶段都在(self):
        self.assertEqual(set(C.STAGES), {1, 2, 3})

    def test_stage3标记丢历史(self):
        self.assertIn("丢历史", C.STAGES[3]["name"])


class TestPaths(unittest.TestCase):
    def test_final_path_扁平化(self):
        p = C.final_path("druid")
        self.assertEqual(p.name, "druid")
        self.assertNotIn("/", p.parent.name)

    def test_大仓排最后(self):
        names = C.targets()
        big = [n for n in names if n in C.DEFER]
        if not big:
            self.skipTest("DEFER 里的仓都已完成")
        last_big = max(names.index(n) for n in big)
        first_small = min((names.index(n) for n in names if n not in C.DEFER),
                          default=len(names))
        self.assertGreater(last_big, first_small)


if __name__ == "__main__":
    unittest.main()
