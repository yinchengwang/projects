---
project: marker
feature: render-config
title: 多格式渲染与配置覆盖
page_type: feature
schema_version: 1
refs:
  - path: marker/renderers/__init__.py
    symbols: [BaseRenderer, CONTENT_REF_RE, _splice_block_html, generate_document_metadata]
  - path: marker/renderers/markdown.py
    symbols: [MarkdownRenderer, Markdownify, convert_table, cleanup_text]
  - path: marker/renderers/json.py
    symbols: [JSONRenderer, JSONBlockOutput, extract_json]
  - path: marker/renderers/chunk.py
    symbols: [ChunkRenderer, json_to_chunks, collect_images]
  - path: marker/util.py
    symbols: [assign_config, strings_to_classes, matrix_intersection_area]
  - path: marker/config/crawler.py
    symbols: [ConfigCrawler, _gather_super_annotations, class_config_map]
  - path: marker/config/parser.py
    symbols: [ConfigParser, generate_config_dict, get_renderer]
---
## 一句话职责

把文档树渲染出的 `<content-ref>` 占位符拼装成 Markdown / JSON / HTML / Chunk 四种输出，并用一套反射式配置系统让 27 个处理器、6 个 builder 的属性都能从 CLI 或 JSON 覆盖。

## 机制是什么

渲染分两层。**第一层在 schema 侧**：`Document.render` / `Block.render`递归遍历 structure，每个 Block 子类的 `assemble_html` 产出带 `<content-ref src='{child.id}'></content-ref>` 占位的 HTML，`BlockOutput` 保存 `html` / `polygon` / `id` / `children` / `section_hierarchy`。**第二层在 renderer 侧**：`BaseRenderer` 用 `CONTENT_REF_RE = re.compile(r"<content-ref src='([^']*)'></content-ref>")` 把占位符替换成子块的真实 HTML。

`BaseRenderer`（`renderers/__init__.py`，169 行）的关键注释解释了为什么要字符串替换：「Resolve `<content-ref>` placeholders by string substitution instead of re-parsing BeautifulSoup at every node of the deep line/span tree (the dominant render cost)」。`_splice_block_html` 递归替换：图片块保留占位符并把裁剪图 base64 塞进 `images` dict，其他块递归内联。最后 `extract_block_html` 对每个顶层块只做一次 BeautifulSoup 规范化（而不是每个节点一次）。

四种输出各有专门 renderer：

- `MarkdownRenderer`（继承 `HTMLRenderer`）：`Markdownify(MarkdownConverter)` 把 HTML 转 Markdown；
- `JSONRenderer`：输出 `JSONOutput(children, metadata)`，每个块带 `polygon` / `bbox` / `section_hierarchy`；
- `ChunkRenderer`（继承 `JSONRenderer`）：`json_to_chunks` 把每个 Page 拍平成 `FlatBlockOutput` 列表；
- `HTMLRenderer`：`splice_content_refs` 支持 `add_block_ids` 与分页 `<div class='page' data-page-id=...>`。

## 怎么实现的

**`Markdownify.convert_table` 是手工网格重建（100 行）。** 它先统计每行的 `colspan` 与 `rowspan`（`rowspan_cols` 把跨Row 的列数加到后续行），得 `total_cols = max(colspans)`，建一个 `grid = [[None]*total_cols for _ in range(total_rows)]`。然后逐单元格填充：跳过已占位置，把值里的 `\n`→空格、`|`→空格（`get_formatted_table_text` 还会 escape `$`），按 rowspan/colspan 占多个格。最后算 `col_widths` 并按列宽 pad 出对齐的 Markdown 表；单行表额外补一条 header line。注释记录了「Sometimes the colspan/rowspan predictions can overflow」时的 `IndexError` 兜底。

**`cleanup_text` 做最终清洗。** `_C0_CONTROL_RE.sub("", full_text)` 删 C0 控制字符，`re.sub(r"\n{3,}", "\n\n", ...)` 与 `re.sub(r"(\n\s){3,}", "\n\n", ...)` 压缩多余空行。`convert_math` 按 `display="block"` 选 `block_math_delimiters`（默认 `$$`）或 `inline_math_delimiters`（默认 `$`）；`convert_div` 在 `paginate_output` 时插入 `{page_id}` + `page_separator`（`"-"*48`）。

**配置链由三个文件构成。**

- `util.assign_config(cls, config)`：先按普通属性名 `setattr`（`if hasattr(cls, k)`），再走类级覆盖——若 key 含类名（`if cls_name not in k: continue`），去掉 `ClassName_` 前缀后再 `setattr`。这就是「processor 特定 options」的实现，例如 `MarkdownRenderer_remove_blocks` 只作用于该类。
- `config/crawler.ConfigCrawler`（114 行）：`_crawl_config` 用 `pkgutil.walk_packages` + `inspect.getmembers(module, inspect.isclass)` 找出所有 `BaseBuilder/BaseProcessor/...` 的子类；`_gather_super_annotations` 沿 `reversed(cls.__mro__)` 自底向上收集注解（子类覆盖父类同名）；`attr_set` 同时收集裸属性名与 `ClassName_attr` 形式。`class_config_map` 存 `(attr_type, formatted_type, default, metadata)`。
- `config/parser.ConfigParser`（238 行）：`generate_config_dict` 把 CLI 选项转成 config dict——`page_range` 用 `parse_range_str` 解析成页码列表（`0,5-10,20`）、`config_json` 直接 `config.update(json.load(f))`、`disable_multiprocessing` 设 `pdftext_workers=1`、`keep_server` 设环境变量 `SURYA_INFERENCE_KEEP_ALIVE=1`。注意「None means not provided；显式 False/0 是真实设置」的注释——这是踩过坑的修复。`get_renderer` 用 `match output_format` 把 `markdown/json/html/chunks` 映射到对应 renderer 类字符串。
- `custom_click_printer.CustomClickPrinter`（`config/printer.py`，111 行）在 `parse_args` 时用 crawler 的 map 动态给 click.command 追加选项——共享属性加 `--attr`，类专属加 `--Class_attr`，`is_flag` 只对「默认 False 的 bool」为真。

## 关键取舍

**源码事实：** `marker/renderers/__init__.py`（169 行）`CONTENT_REF_RE = re.compile(r"<content-ref src='([^']*)'></content-ref>")`，`_splice_block_html` 的注释原文是「Resolve content-ref placeholders by string substitution instead of re-parsing BeautifulSoup at every node of the deep line/span tree (the dominant render cost)」。`marker/renderers/markdown.py`（328 行）`convert_table` 手工重建 grid，用 `rowspan_cols` 把跨行的列数累加到后续行，`col_widths` 按列宽 pad，单行表额外 `add_header_line`；`cleanup_text` 用 `_C0_CONTROL_RE` 删控制字符并 `re.sub(r"\n{3,}", "\n\n", ...)`。`marker/util.py`（223 行）`assign_config` 先按裸属性名 setattr，再对含类名的 key 去前缀做类级覆盖（注释示例「MarkdownRenderer_remove_blocks」）。`marker/config/crawler.py`（114 行）`_gather_super_annotations` 沿 `reversed(cls.__mro__)` 收集；`marker/config/parser.py`（238 行）`generate_config_dict` 注释「None means not provided. Explicit falsy values (False, 0) are real settings and must flow through」，`page_range` 用 `parse_range_str` 解析。

**架构推论：** 「字符串替换占位符」把渲染成本从「每节点一次 BeautifulSoup 解析」降到「每顶层块一次」，是实测驱动的性能优化。

**架构推论：** 配置反射让新增 processor 的属性自动变成 CLI 选项，零手工注册，但代价是配置面完全由注解驱动，注解遗漏就静默不可配。

**架构推论：** `None` 与显式 `False` 的区分是「三态配置」（未指定 / 关 / 开）的现实需求，注释说明这是踩过坑的修复。

**而有一处主核明显更强：「配置来源要能对外查询」。** marker 的 config dict 在进程内传递，跑完不留痕；主核有 `pg_settings.source` 式的配置来源意识与 `EXPLAIN ANALYZE` 的执行路径视图，能回答「这个值从哪来、为什么这样跑」。

对 agent 工程最直接的价值有五条。其一，**占位符拼装替代树遍历**。其二，**属性注解即配置面**。其三，**类级覆盖实现细粒度 options**。其四，**三态配置要区分未指定与关**。其五，**配置来源要能对外查询**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/renderers/__init__.py` | `BaseRenderer` / `CONTENT_REF_RE` | 占位符拼装基类（169 行） |
| `marker/renderers/__init__.py` | `_splice_block_html` | 字符串替换递归内联 |
| `marker/renderers/markdown.py` | `MarkdownRenderer` / `Markdownify` | HTML → Markdown（328 行） |
| `marker/renderers/markdown.py` | `convert_table` / `cleanup_text` | 表格网格重建与清洗 |
| `marker/renderers/json.py` | `JSONRenderer` / `extract_json` | 结构化 JSON 输出（91 行） |
| `marker/renderers/chunk.py` | `ChunkRenderer` / `json_to_chunks` | 拍平块输出（112 行） |
| `marker/util.py` | `assign_config` / `strings_to_classes` | 配置覆盖与类路径白名单（223 行） |
| `marker/config/crawler.py` | `ConfigCrawler` / `_gather_super_annotations` | 反射生成配置面（114 行） |
| `marker/config/parser.py` | `ConfigParser` / `generate_config_dict` | CLI → config dict（238 行） |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 源码：marker/renderers/__init__.py](https://github.com/datalab-to/marker/blob/main/marker/renderers/__init__.py)
- [marker 源码：marker/config/crawler.py](https://github.com/datalab-to/marker/blob/main/marker/config/crawler.py)
- [主核 engine/db 公共 API](https://github.com/yinchengwang/projects/blob/main/engine/db/include/db.h)

## 与主核 / AI 的关系

多格式渲染与配置覆盖的「占位符拼装 + 反射配置」与主核（多模态数据库内核）在**「输出视图与内部表示解耦、配置面可枚举」**上同构。

**「`content-ref` 占位符拼装」对应主核的虚拟表。** `ft_docs` / `geo_points` / `ts_readings` 是「内部模态 → SQL 视图」的投影，让调用方按统一接口读；`BlockOutput.html` 里的占位符是「内部树 → 输出文本」的投影，renderer 负责填充。

**「`assign_config` 的类级覆盖」对应主核 `pg_settings.source` 的配置来源。** `ClassName_attr` 明确「这个配置只作用于这个类」，与 PG 记录「这个 GUC 是 default / env / ALTER SYSTEM 设的」一样，都是「配置作用域要清晰」。

**「`ConfigCrawler` 反射配置面」对应主核 `pg_locks` / `pg_stat_activity` 系统视图。** 都是「系统能自描述自己有哪些可调项/运行状态」——marker 把注解反射成 CLI，PG 把内部状态暴露成系统表。

**「三态配置（None/False/True）」对应主核 `DB_E_NOTSUP` 的能力协商。** None=自动、False=关、True=开，是「显式声明能力开关」；`DB_E_NOTSUP` 是「这张表没这个能力」，同属「不猜、要显式」。

对 agent 工程的启示：其一，**占位符拼装替代树遍历**；其二，**属性注解即配置面**；其三，**类级覆盖实现细粒度 options**；其四，**三态配置要区分未指定与关**；其五，**配置来源要能对外查询**。
