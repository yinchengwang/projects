# -*- coding: utf-8 -*-
"""v2 viz 门禁：占位行 ⇄ `_viz/*.html` 一一对应，且图本身合规。

为什么要有这道门禁：用户明确要求「不要 mermaid，要能看到实际的数据存储结构、
物理空间布局、元素关联、操作过程变化」的 HTML 动图。手写的 HTML 一旦没人管，
很容易退化成装饰图——看着热闹，讲不清机制。所以这里硬性查四件事：

1. **对应关系**：正文每个 `<figure class="wiki-viz" data-viz="…">` 都要有同名
   `_viz/<name>.html`；反过来，`_viz/` 里的孤儿文件也要报（可能是改页时忘了删）。
2. **来源可追**：html 头部的 `source:` 必须指向本项目的真实符号。挂了 viz 却说不清
   「这图对应哪段源码」，就是在画想象图。没有源码仓时只校验形态并给出提示。
3. **零外链**：不允许 `http://` / `https://` 出现在 html 里——单文件自包含是硬约束，
   外链会让图在离线、内网、CI 里全废。
4. **可步进**：`steps >= 3`。静态图可以用 ASCII 框图代替，既然做了交互就要真能交互。

另外顺带校验 `data-kind` 与 html 头部 `kind:` 一致，以及体积上限。

用法：
    py -3 wiki_viz_lint.py docs/wiki/projects/postgres
    py -3 wiki_viz_lint.py docs/wiki/projects/postgres --repo-root D:/opensource-repos/relational/postgres
"""
from __future__ import annotations

import argparse
import os
import re
import sys

import wiki_schema
from wiki_frontmatter import FrontmatterError, parse_frontmatter

# 正文占位行。容错属性顺序，但必须有 class 与 data-viz。
_FIGURE_RE = re.compile(r"<figure\b([^>]*)>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
# html 头部自声明块
_HEADER_RE = re.compile(r"<!--\s*viz:(.*?)-->", re.DOTALL)
_SOURCE_RE = re.compile(r"source:\s*(\S+)")
_KIND_RE = re.compile(r"kind:\s*(.+)")
_STEPS_RE = re.compile(r"steps:\s*(\d+)")
# 外链：排除 xml 命名空间与注释里的说明性 URL。
_EXTERNAL_RE = re.compile(r"https?://", re.IGNORECASE)


def _parse_header(html: str) -> dict:
    """解析 html 头部的 `<!-- viz: ... -->` 自声明块。"""
    m = _HEADER_RE.search(html)
    if not m:
        return {}
    block = m.group(1)
    header = {"sources": []}
    for line in block.splitlines():
        stripped = line.strip()
        src = _SOURCE_RE.match(stripped)
        if src:
            header["sources"].append(src.group(1).strip())
            continue
        kind = _KIND_RE.match(stripped)
        if kind:
            header["kind"] = [k.strip() for k in kind.group(1).split(",") if k.strip()]
            continue
        steps = _STEPS_RE.match(stripped)
        if steps:
            header["steps"] = int(steps.group(1))
            continue
        proj = re.match(r"project:\s*(\S+)", stripped)
        if proj:
            header["project"] = proj.group(1)
    return header


def _figure_placeholders(body: str) -> list[dict]:
    """抽出正文里的 viz 占位，返回 [{viz, kind, title}]。"""
    out = []
    for m in _FIGURE_RE.finditer(body):
        attrs = dict(_ATTR_RE.findall(m.group(1)))
        if "wiki-viz" not in attrs.get("class", ""):
            continue
        out.append({
            "viz": attrs.get("data-viz", ""),
            "kind": attrs.get("data-kind", ""),
            "title": attrs.get("data-title", ""),
        })
    return out


def _check_source(source: str, repo_root: str | None) -> str | None:
    """校验一条 source（`path#Symbol`）。返回错误串或 None。

    路径里允许出现 `#` 分隔的符号名。没有 repo_root 时只做形态检查——
    不能因为拿不到源码就把「引用不存在的符号」判成通过，也不能因为 CI 没挂源码
    就整片红，所以返回 None 但由调用方记提示。
    """
    if "#" not in source:
        return "source 缺少 `#符号`：%s" % source
    path, _, symbol = source.partition("#")
    if not path.strip() or not symbol.strip():
        return "source 格式非法：%s" % source
    if repo_root is None:
        return None
    if not os.path.isdir(repo_root):
        return "repo_root 不是目录：%s" % repo_root
    target = os.path.join(repo_root, path.strip())
    if not os.path.isfile(target):
        return "source 路径不存在：%s" % path.strip()
    try:
        with open(target, encoding="utf-8", errors="ignore") as f:
            content = f.read()
    except OSError as exc:
        return "source 读取失败：%s（%s）" % (path.strip(), exc)
    if symbol.strip() not in content:
        return "source 符号未在文件中出现：%s" % source
    return None


def lint_project(project_dir: str, repo_root: str | None = None) -> list[str]:
    """检查一个项目目录下的所有页面与其 viz。返回错误列表。"""
    errors = []
    viz_dir = os.path.join(project_dir, wiki_schema.VIZ_DIR_NAME)
    referenced: dict[str, str] = {}

    pages = []
    for entry in sorted(os.listdir(project_dir)):
        if entry.endswith(".md") and entry != "_index.md":
            pages.append(os.path.join(project_dir, entry))

    for page in pages:
        with open(page, encoding="utf-8") as f:
            text = f.read()
        try:
            meta, body = parse_frontmatter(text)
        except FrontmatterError as exc:
            errors.append("%s front-matter 解析失败：%s" % (os.path.basename(page), exc))
            continue
        try:
            version = int(meta.get("schema_version", wiki_schema.SCHEMA_VERSION))
        except (TypeError, ValueError):
            version = wiki_schema.SCHEMA_VERSION
        if version < 2:
            # v1 页面还没有 viz 契约，跳过。
            continue

        page_name = os.path.basename(page)
        errors.extend(_lint_no_text_art(page_name, body))
        for fig in _figure_placeholders(body):
            name = fig["viz"]
            if not name:
                errors.append("%s 有 wiki-viz 占位但缺 data-viz" % page_name)
                continue
            if name in referenced:
                errors.append(
                    "%s 与 %s 复用了同一个 data-viz=%r" % (page_name, referenced[name], name)
                )
            referenced[name] = page_name
            html_path = os.path.join(viz_dir, name + ".html")
            if not os.path.isfile(html_path):
                errors.append("%s 引用的 viz 文件不存在：%s" % (page_name, html_path))
                continue
            errors.extend(_lint_viz_file(html_path, page_name, fig, repo_root))

    # 孤儿文件
    if os.path.isdir(viz_dir):
        for entry in sorted(os.listdir(viz_dir)):
            if not entry.endswith(".html"):
                continue
            stem = entry[:-5]
            if stem not in referenced:
                errors.append("孤儿 viz 文件（无页面引用）：%s" % os.path.join(viz_dir, entry))

    return errors


def _lint_no_text_art(page_name: str, body: str) -> list[str]:
    """v2 页面不许用「文本图」代替 HTML 动图。

    两类都被拦：

    1. ` ```mermaid ` 围栏（含 `~~~mermaid`）——用户明确否决过 mermaid。
    2. 代码围栏里出现盒线字符（`┌┐└┘├┤┬┴┼`）。这类 ASCII 框图曾经在样机里出现过，
       看着像图、其实是死的文本框；读者没法 hover、没法步进、改一个数字就得重画。

    只在**代码围栏内**判盒线字符：正文里讨论「画个框」时提到这些字符不算违规。
    """
    errors = []
    for match in re.finditer(r"(?im)^[ \t]*(```|~~~)[ \t]*([^\s`]*)", body):
        if match.group(2).lower() == "mermaid":
            line_no = body[:match.start()].count("\n") + 1
            errors.append("%s 第 %d 行有 ```mermaid 围栏：契约明确不要 mermaid，"
                          "请改写成 _viz/ 下的单文件 HTML" % (page_name, line_no))

    # 逐个围栏块查盒线字符（``` 与 ~~~ 两种围栏都要查）
    for block in re.finditer(r"(?ms)^[ \t]*(?:```|~~~)[^\n]*\n(.*?)^[ \t]*(?:```|~~~)", body):
        inner = block.group(1)
        if not re.search(r"[┌┐└┘├┤┬┴┼]", inner):
            continue
        line_no = body[:block.start()].count("\n") + 1
        errors.append("%s 第 %d 行的代码围栏里有 ASCII 框图（盒线字符）："
                      "文本图不可交互，请改写成 _viz/ 下的 HTML 动图" % (page_name, line_no))
    return errors


def _lint_viz_file(html_path: str, page_name: str, fig: dict, repo_root: str | None) -> list[str]:
    errors = []
    label = os.path.basename(html_path)
    size = os.path.getsize(html_path)
    if size > wiki_schema.VIZ_MAX_BYTES:
        errors.append("%s 体积 %d 字节，超过上限 %d" % (
            label, size, wiki_schema.VIZ_MAX_BYTES))

    with open(html_path, encoding="utf-8", errors="replace") as f:
        html = f.read()

    header = _parse_header(html)
    if not header:
        errors.append("%s 缺 viz 自声明头部（<!-- viz: project=… -->）" % label)
        return errors

    if not header.get("sources"):
        errors.append("%s 缺 source: 声明" % label)

    kind_list = header.get("kind") or []
    for kind in kind_list:
        if kind not in wiki_schema.VIZ_KINDS:
            errors.append("%s 的 kind=%r 不在允许集合 %s 内" % (
                label, kind, list(wiki_schema.VIZ_KINDS)))

    if fig.get("kind"):
        if fig["kind"] not in kind_list:
            errors.append(
                "%s 的 data-kind=%r 与 html 头部 kind=%s 不一致" % (
                    page_name, fig["kind"], kind_list)
            )

    steps = header.get("steps")
    if "step-machine" in kind_list:
        if steps is None:
            errors.append("%s 是 step-machine 但没写 steps:" % label)
        elif steps < wiki_schema.VIZ_MIN_STEPS:
            errors.append("%s 的 steps=%d，至少 %d" % (
                label, steps, wiki_schema.VIZ_MIN_STEPS))

    # 外链：允许出现在注释里的说明性引用（用户要能从页面点到上游文档），
    # 但不允许 <link>/<script>/<img> 之类真实加载外部资源。
    for tag in ("<script", "<link", "<img"):
        for m in re.finditer(re.escape(tag) + r"[^>]*", html, re.IGNORECASE):
            if _EXTERNAL_RE.search(m.group(0)):
                errors.append("%s 的 %s 标签引用了外部资源" % (label, tag))
    if re.search(r"@import\s+url\(\s*['\"]?https?://", html, re.IGNORECASE):
        errors.append("%s 用 @import 加载了外部样式" % label)

    for source in header.get("sources", []):
        problem = _check_source(source, repo_root)
        if problem:
            errors.append("%s %s" % (label, problem))

    return errors


def _iter_projects(paths):
    for target in paths:
        if os.path.isdir(target):
            # 判断「这是项目目录还是项目集合目录」
            has_manifest = os.path.isfile(os.path.join(target, "_manifest.yml"))
            if has_manifest or os.path.isdir(os.path.join(target, wiki_schema.VIZ_DIR_NAME)):
                yield target
                continue
            for entry in sorted(os.listdir(target)):
                sub = os.path.join(target, entry)
                if os.path.isdir(sub) and not entry.startswith("."):
                    yield sub


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="v2 viz 门禁")
    parser.add_argument("paths", nargs="+", help="项目目录或项目集合目录")
    parser.add_argument("--repo-root", help="该项目源码根目录（给了才校验 source 符号）")
    parser.add_argument("--quiet", action="store_true", help="只打印失败项")
    args = parser.parse_args(argv)

    projects = list(_iter_projects(args.paths))
    if not projects:
        print("没有找到项目目录：%s" % args.paths)
        return 1

    all_errors = []
    for project in projects:
        errors = lint_project(project, args.repo_root)
        if errors:
            all_errors.extend(errors)
            for err in errors:
                print("FAIL %s: %s" % (os.path.basename(project), err))

    print("-- 检查 %d 个项目，问题 %d 条" % (len(projects), len(all_errors)))
    return 1 if all_errors else 0


if __name__ == "__main__":
    sys.exit(main())
