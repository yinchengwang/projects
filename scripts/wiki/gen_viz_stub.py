# -*- coding: utf-8 -*-
"""生成 viz 初稿：从 refs 指向的结构体定义里抽字段，吐一个能跑的骨架。

**它不猜偏移、不猜 padding、不猜类型宽度。** 那些必须按源码与平台 ABI 人工核对——
猜错就是给读者编造事实，比没有图更糟。所以本脚本只做三件事：

1. 找到 `refs` 里指向的 C 结构体定义，抽出字段名与声明类型（原文照抄）
2. 生成一篇结构正确的 HTML：头部自声明、可 hover 的字段条、图例、说明
3. 把「待人工填」的位置显式标成 TODO，让门禁与人都能看见

无 C 结构体可抽时（Go/Java/Rust/Python 项目），只生成带 TODO 的空骨架。

用法：
    py -3 gen_viz_stub.py --project postgres --feature heap-page-layout \\
        --repo-root D:/opensource-repos/relational/postgres \\
        --struct src/include/storage/bufpage.h#PageHeaderData \\
        --out ../../docs/wiki/projects/postgres/_viz/heap-page-layout.html

    py -3 gen_viz_stub.py --kind step-machine --project kafka --feature log-index \\
        --repo-root D:/opensource-repos/stream/kafka \\
        --source storage/src/main/java/org/apache/kafka/storage/internals/log/OffsetIndex.java#OffsetIndex \\
        --out ../../docs/wiki/projects/kafka/_viz/log-index.html
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parent / "viz_templates"

# C 结构体：typedef struct … { … } Name; 与 struct Name { … };
_C_STRUCT_START = re.compile(r"(?:typedef\s+)?struct\s+(\w*)\s*\{")
_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
# 字段行：`类型 名字;` 或 `类型 名字 : 位宽;`，允许指针、数组、函数指针
_FIELD_RE = re.compile(
    r"^\s*([A-Za-z_][\w\s\*]*?)\s+"       # 类型（可含 * 与空格）
    r"(\*?\w+)"                            # 名字（可带前导 *，故前一组可能吃掉它）
    r"(\s*\[[^\]]*\])?\s*;"                # 可选数组维度
)

# 常见 C 类型在 LP64 / Windows x64 上的宽度（字节）。只用于**预填候选值**，
# 生成结果里凡是没把握的一律标 TODO，要求人工确认。
TYPE_SIZES = {
    "char": 1, "signed char": 1, "unsigned char": 1, "uint8": 1, "int8": 1, "bool": 1,
    "short": 2, "unsigned short": 2, "int16": 2, "uint16": 2, "int16_t": 2, "uint16_t": 2,
    "int": 4, "unsigned int": 4, "unsigned": 4, "int32": 4, "uint32": 4,
    "int32_t": 4, "uint32_t": 4, "float": 4,
    "long": 8, "unsigned long": 8, "long long": 8, "size_t": 8, "int64": 8,
    "uint64": 8, "int64_t": 8, "uint64_t": 8, "double": 8, "pointer": 8,
}

# 项目内 typedef 别名：typedef <base> <Name>; —— 用来把 LocationIndex 这类
# 别名还原到 uint16，否则每个自定义类型都会变成 TODO。
_TYPEDEF_RE = re.compile(r"typedef\s+([A-Za-z_][\w\s\*]*?)\s+([A-Za-z_]\w*)\s*;")


def collect_typedefs(repo_root: Path) -> dict[str, str]:
    """扫全仓的有序 typedef（单行形态），返回 {别名: 基础类型}。

    只处理 `typedef uint16 LocationIndex;` 这种简单形态；函数指针与结构体
    别名不参与——它们本来就该由人工填。
    """
    aliases: dict[str, str] = {}
    for path in repo_root.rglob("*"):
        if path.suffix not in {".h", ".hpp", ".c", ".cc", ".cpp"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "typedef" not in text:
            continue
        for m in _TYPEDEF_RE.finditer(text):
            base = re.sub(r"\s+", " ", m.group(1).strip())
            name = m.group(2).strip()
            # 只收基础类型链，避免把 struct 别名当尺寸。
            if base and not base.startswith(("struct ", "union ", "enum ")) and "*" not in base:
                aliases.setdefault(name, base)
    return aliases


def resolve_size(ftype: str, aliases: dict[str, str], depth: int = 4) -> int | None:
    """顺着 typedef 链解析到字节数；解析不到返回 None。"""
    key = re.sub(r"\s+", " ", ftype.replace("const", "").strip())
    seen = set()
    while depth > 0 and key not in seen:
        seen.add(key)
        if key in TYPE_SIZES:
            return TYPE_SIZES[key]
        nxt = aliases.get(key)
        if not nxt:
            return None
        key = re.sub(r"\s+", " ", nxt.strip())
        depth -= 1
    return None


def read_struct(path: Path, struct_name: str) -> list[tuple[str, str]]:
    """从源文件里抽出结构体字段的 (类型, 名字)，保持声明顺序。"""
    text = path.read_text(encoding="utf-8", errors="ignore")
    text = _COMMENT_RE.sub("", text)

    for match in _C_STRUCT_START.finditer(text):
        name = match.group(1)
        start = match.end()
        depth = 1
        i = start
        while i < len(text) and depth > 0:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
            i += 1
        body = text[start:i - 1]
        # 取 `} Name;` 里的名字，或 struct 后面自带的名字
        tail = text[i:i + 80]
        declared = re.match(r"\s*(\w+)\s*;", tail)
        actual = name or (declared.group(1) if declared else "")
        if actual != struct_name:
            continue

        fields = []
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("{"):
                continue
            m = _FIELD_RE.match(line)
            if not m:
                continue
            ftype = m.group(1).strip()
            fname = m.group(2).strip().lstrip("*")
            if not fname or fname in {"if", "for", "while", "return", "sizeof"}:
                continue
            if ftype in {"if", "for", "while", "return"}:
                continue
            # 指针统一记成 pointer，维度提示交给人工。
            if "*" in m.group(1) or m.group(2).startswith("*"):
                ftype = "pointer"
            fields.append((ftype, fname))
        return fields
    return []


def guess_size(ftype: str, aliases: dict[str, str] | None = None) -> int | None:
    """给候选宽度，仅作 TODO 提示。"""
    if aliases is not None:
        return resolve_size(ftype, aliases)
    key = ftype.replace("const", "").strip()
    key = re.sub(r"\s+", " ", key)
    return TYPE_SIZES.get(key)


def render(kind: str, project: str, feature: str, sources: list[str],
           fields: list[tuple[str, str]], title: str,
           aliases: dict[str, str] | None = None) -> str:
    """把骨架模板填成一个具体的 viz 文件。"""
    template_path = TEMPLATE_DIR / (kind + ".html")
    template = template_path.read_text(encoding="utf-8")

    header_lines = [
        "<!-- viz: project=%s feature=%s" % (project, feature),
    ]
    for src in sources:
        header_lines.append("     source: %s" % src)
    header_lines.append("     kind: %s" % kind)
    if kind == "step-machine":
        header_lines.append("     steps: 3")
    header_lines.append("-->")
    header = "\n".join(header_lines)

    # 换掉模板自带的头部声明块
    template = re.sub(r"<!--\s*viz:.*?-->\s*", header + "\n", template, count=1, flags=re.DOTALL)

    # 换掉标题里的示例名
    template = template.replace(
        "<h2>PageHeaderData —— 页头 24 字节</h2>",
        "<h2>%s</h2>" % title,
    )

    if kind == "struct-layout" and fields:
        rows = []
        for ftype, fname in fields:
            size = guess_size(ftype, aliases)
            size_text = str(size) if size else "TODO"
            rows.append(
                '  { name: "%s", type: "%s", size: %s, offset: TODO,  '
                'note: "TODO：这个字段负责什么，读者为什么要关心它" }'
                % (fname, ftype, size_text)
            )
        block = "var FIELDS = [\n" + ",\n".join(rows) + "\n];"
        template = re.sub(
            r"var FIELDS = \[.*?\];",
            block,
            template,
            count=1,
            flags=re.DOTALL,
        )
        template = template.replace(
            "var TOTAL = 24;",
            "var TOTAL = TODO;  // 结构体总字节数，按人工核对的偏移表填",
        )

    template = template.replace(
        "骨架说明：",
        "生成于 gen_viz_stub.py，**尚未填入真实数值**。TODO 必须逐个按源码核对后删除。骨架说明：",
    )
    return template


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成 viz 初稿（不猜偏移）")
    parser.add_argument("--project", required=True)
    parser.add_argument("--feature", required=True)
    parser.add_argument("--kind", default="struct-layout",
                        choices=["struct-layout", "space-scale", "graph-relate", "step-machine"])
    parser.add_argument("--repo-root", help="源码仓根目录")
    parser.add_argument("--struct", help="形如 path#StructName，用于 struct-layout 抽字段")
    parser.add_argument("--source", action="append", default=[],
                        help="source: 声明，形如 path#Symbol，可重复")
    parser.add_argument("--title", help="图标题")
    parser.add_argument("--out", required=True, help="输出 html 路径")
    args = parser.parse_args(argv)

    sources = list(args.source)
    fields: list[tuple[str, str]] = []
    aliases: dict[str, str] = {}

    if args.struct:
        if not args.repo_root:
            parser.error("--struct 需要 --repo-root")
        path_part, _, struct_name = args.struct.partition("#")
        target = Path(args.repo_root) / path_part
        if not target.is_file():
            parser.error("源码文件不存在：%s" % target)
        fields = read_struct(target, struct_name)
        if not fields:
            print("警告：在 %s 里没找到 struct %s 的字段" % (target, struct_name), file=sys.stderr)
        sources.insert(0, args.struct)
        # typedef 别名要扫全仓：LocationIndex 定义在别处。
        aliases = collect_typedefs(Path(args.repo_root))

    if not sources:
        parser.error("至少给一个 --source 或 --struct")

    title = args.title or ("%s · %s" % (args.feature, args.kind))
    html = render(args.kind, args.project, args.feature, sources, fields, title, aliases)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")

    print("已写 %s（%d 字节）" % (out, len(html.encode("utf-8"))))
    if fields:
        print("抽出 %d 个字段：" % len(fields))
        for ftype, fname in fields:
            size = guess_size(ftype, aliases)
            print("  %-22s %-20s %s" % (ftype, fname, ("%d B（待核对）" % size) if size else "TODO"))
    print("\n下一步：按源码核对 offset 与 TOTAL，删掉所有 TODO，再跑 wiki_viz_lint.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
