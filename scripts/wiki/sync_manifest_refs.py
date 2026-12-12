# -*- coding: utf-8 -*-
"""把页面 front-matter 的 refs 同步到 manifest 对应页条目。

**为什么需要这个工具**：`wiki_manifest_lint` 的 `lint_page_refs` 要求「页面
front-matter 的 refs 与 manifest 该页 refs 逐条相同、顺序相同」。写页的 agent
经常只改了页面没改 manifest（或反过来），导致每个批次都有 1–3 个项目要返工。

**为什么不能简单替换文本块**：manifest 的 refs 是 6 空格缩进（`      - path:`），
页面 front-matter 的是 2 空格（`  - path:`）。直接拼接会生成非法 YAML。
本脚本按行定位「该 feature 的 refs 起止行」，整段替换，并保持 6 空格缩进。
"""
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")

PROJ = r"C:\code\projects\docs\wiki\projects"


def page_refs(md_path):
    """从页面 front-matter 取 refs 列表，返回 ['path|sym1,sym2', ...]。"""
    text = open(md_path, encoding="utf-8").read()
    if not text.startswith("---"):
        raise SystemExit("%s 没有 front-matter" % md_path)
    second = text.index("\n---", 3)
    fm = text[3:second]
    if "refs:" not in fm:
        raise SystemExit("%s 的 front-matter 没有 refs" % md_path)
    body = fm[fm.index("refs:"):].splitlines()[1:]
    out = []
    cur = None
    for ln in body:
        s = ln.strip()
        if s.startswith("- path:"):
            cur = {"path": s[len("- path:"):].strip(), "symbols": ""}
            out.append(cur)
        elif s.startswith("symbols:") and cur is not None:
            cur["symbols"] = s[len("symbols:"):].strip()
    return [(r["path"], r["symbols"]) for r in out]


def sync(proj_dir, feature, page_file):
    md = "%s/%s/%s" % (PROJ, proj_dir, page_file)
    mf = "%s/%s/_manifest.yml" % (PROJ, proj_dir)
    refs = page_refs(md)
    if not refs:
        raise SystemExit("%s 没有解析出 refs" % md)

    new_block = ["    refs:"]
    for path, syms in refs:
        new_block.append("      - path: %s" % path)
        new_block.append("        symbols: %s" % syms)

    lines = open(mf, encoding="utf-8").read().splitlines()
    start = None
    for i, ln in enumerate(lines):
        if ln == "  - feature: %s" % feature:
            start = i
            break
    if start is None:
        raise SystemExit("manifest 里找不到 feature: %s" % feature)

    # 下一个条目开头（或文件末尾的 --- 或 EOF）
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].startswith("  - feature: ") or lines[i].strip() == "---":
            end = i
            break

    refs_at = None
    for i in range(start, end):
        if lines[i] == "    refs:":
            refs_at = i
            break
    if refs_at is None:
        raise SystemExit("%s 的 %s 条目没有 refs: 行" % (mf, feature))

    new_lines = lines[:refs_at] + new_block + lines[end:]
    open(mf, "w", encoding="utf-8", newline="\n").write("\n".join(new_lines) + "\n")
    print("已同步 %s / %s：%d 条 refs" % (proj_dir, feature, len(refs)))


if __name__ == "__main__":
    if len(sys.argv) != 4:
        raise SystemExit("用法: sync_manifest_refs.py <项目目录> <feature> <页面文件名>")
    sync(sys.argv[1], sys.argv[2], sys.argv[3])
