# -*- coding: utf-8 -*-
"""按磁盘现状重建 D:\\opensource-repos\\INDEX.yml。

单独一个脚本而不是塞进 move_repos：索引要能在任何时刻从磁盘重算，
不依赖「上一次迁移的清单」。这样手工搬过、手工删过之后都能自愈。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(r"D:\opensource-repos")
STATUS = Path(r"C:\code\projects\docs\wiki\wiki-project-status.yml")
ALIAS = {"mysql": "mysql-server", "sqlite3": "sqlite"}
MANUAL = {
    # catalog slug 与仓目录名不同形的
    "text-generation-inference": "ai/llm",
    "TransformerEngine": "ai/llm",
    "DeepSpeed": "ai/llm",
    "Megatron-LM": "ai/llm",
    # 尚未进入 catalog 的候选快照（planned 阶段的调研用），按内容归类
    "mem0-main": "ai/agent",
    "cognita-main": "ai/rag",
    "HippoRAG-main": "ai/rag",
    "KAG-master": "ai/rag",
    "openrag-main": "ai/rag",
    "quivr-main": "ai/rag",
    "RAG-Anything-main": "ai/rag",
    "artemis": "stream",
}


def catalog_models() -> dict[str, str]:
    txt = STATUS.read_text(encoding="utf-8")
    out = {}
    for m in re.finditer(
        r"- slug:\s*(\S+)\s*\r?\n\s*model:\s*(\S+)\s*\r?\n\s*repo:\s*(\S+)\s*\r?\n\s*state:\s*(\S+)", txt
    ):
        out[ALIAS.get(m.group(1), m.group(1))] = m.group(2)
    out.update(MANUAL)
    return out


def main() -> int:
    models = catalog_models()
    rows = []
    for group in sorted(p for p in ROOT.iterdir() if p.is_dir()):
        for repo in sorted(p for p in group.iterdir() if p.is_dir()):
            rows.append((repo.name, group.name, repo.relative_to(ROOT).as_posix()))
    rows.sort(key=lambda r: (r[1], r[0].lower()))

    lines = [
        "# 开源代码仓统一存放索引（由 wiki 工装读取，勿手改排序）",
        "# 结构：仓库按 catalog 的 model 分类放在同名子目录下（ai/agent → ai-agent）",
        "# 生成方式：python scripts/wiki/rebuild_repo_index.py（按磁盘现状重算）",
        "root: D:/opensource-repos",
        "repos:",
    ]
    missing = []
    for name, folder, rel in rows:
        model = models.get(name)
        if model is None:
            missing.append(name)
            model = "_unsorted"
        lines.append(f"  - name: {name}")
        lines.append(f"    model: {model}")
        lines.append(f"    path: {rel}")

    (ROOT / "INDEX.yml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"已写 {ROOT / 'INDEX.yml'}（{len(rows)} 条）")
    if missing:
        print(f"警告：{len(missing)} 个仓库在 catalog 里找不到 model，已记为 _unsorted：", file=sys.stderr)
        for name in missing:
            print(f"  {name}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
