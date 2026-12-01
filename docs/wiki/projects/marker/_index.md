---
project: marker
page_type: overview
display_name: Marker
repo: https://github.com/datalab-to/marker
license: Apache-2.0
language: Python
stars: 41109
stars_as_of: 2026-11-29
refs:
  - path: marker/converters/pdf.py
    symbols: [PdfConverter, build_document]
  - path: marker/schema/registry.py
    symbols: [BLOCK_REGISTRY, get_block_class]
  - path: marker/builders/line.py
    symbols: [LineBuilder, score_text_garble]
---
## 一句话职责

把 PDF、图片、Office、HTML 等多格式文档转换成带结构的 Markdown / JSON / HTML / Chunk，用「provider → builder → processor → renderer」四段管线和页级 OCR 路由，把版面、表格、公式、图像变成可再加工的结构化文本。

## 机制是什么

marker 2.2.1 把自己定位成「文档 → 结构化 Markdown」的转换框架。它不是单体转换器，而是把每一步拆成可替换组件：

- **provider**：`BaseProvider` 及 `PdfProvider`/`ImageProvider`/`HTMLProvider` 等，把文件变成页和文本行（`ProviderOutput`）；`provider_from_filepath` 先用 `filetype`/BeautifulSoup 识别内容，再回退到扩展名。
- **builder**：`DocumentBuilder` 造空文档树，`LayoutBuilder` 跑布局检测，`LineBuilder` 判定文本层好坏并合并行，`OcrBuilder` 对坏页做整页 OCR，`StructureBuilder` 归纳 caption/list 分组。
- **processor**：`BaseProcessor` 家族共 27 个默认处理器（`TextProcessor`、`TableProcessor`、`EquationProcessor`、一堆 `LLM*Processor`……），按顺序原地修改文档树。
- **renderer**：`BaseRenderer` 的 `MarkdownRenderer`/`JSONRenderer`/`ChunkRenderer`，把渲染出的 `<content-ref>` 占位符拼成最终文本。

**独有面一：页级智能路由。** `LineBuilder.score_text_garble` 用纯 Python 正则判定文本层是否损坏（PUA 字符、错位字形、粘连连字、legacy 字体），`has_non_latin_script` 判定非拉丁文，`DocumentBuilder.page_needs_highres` 只为含表格/公式/化学块的页渲染 192dpi 高清图。

**独有面二：schema 是树 + 占位符渲染。** `Document` → `PageGroup` → `Block`，`BlockId` 形如 `/page/3/Text/12`；`assemble_html` 发出 `<content-ref src='...'>`，renderer 用字符串替换而非逐节点重解析拼装。

**独有面三：配置反射 + 依赖注入。** `ConfigCrawler` 扫描所有 `Annotated` 属性生成 CLI；`assign_config` 支持 `ClassName_attr` 类级覆盖；`BaseConverter.resolve_dependencies` 按构造签名从 `artifact_dict` 注入模型。

## 怎么实现的

本文按 5 组 10 篇组织：A 文档模型与注册、B 输入与后端、C 构建与路由、D 处理器链、E 渲染与配置，每组 2 篇。

**A 组**讲数据骨架。文档树那篇讲 `Document.get_page` 的自愈 `_page_index`、`Block.structure_index` 的 O(1) 缓存、`BlockId` 的字符串寻址、`Line.strip_trailing_hyphens` 的跨行连字符；注册那篇讲 `BLOCK_REGISTRY` 用字符串路径 + `import_module` 延迟加载、`register_block_class` 支持 override、`SURYA_LABEL_TO_BLOCK_TYPE` 的标签映射与断言。

**B 组**讲输入。后端选择那篇讲 `provider_from_filepath` 的 filetype/BeautifulSoup 识别与 `provider_from_ext` 回退、`BaseProvider` 的上下文管理器契约；PDF provider 那篇讲 `pdftext_extraction` 的 span/char 结构、`detect_bad_ocr` 的空格/换行/字母比阈值、`check_page` 的不可见字体与大图判定。

**C 组**讲装配。转换管线那篇讲 `PdfConverter` 的模式自动选择、27 个默认处理器、`resolve_dependencies` 注入与 LLM 服务注入、`initialize_processors` 把简单 LLM 处理器合并成一个 meta 处理器；构建路由那篇讲 `LayoutBuilder` 的三分支布局、`LineBuilder` 的坏页/坏块标记、`OcrBuilder` 整页 OCR 与单块修补、`StructureBuilder` 的 caption 合并与列表切分。

**D 组**讲清理。文本清理那篇讲 `TextProcessor` 的跨栏/跨页续接判定、`LineMergeProcessor` 的行合并重合度判据；表格公式那篇讲 `TableProcessor` 的 pdftext 网格重建 + OCR 兜底、`EquationProcessor` 的行内公式 OCR。

**E 组**讲输出与配置。LLM 那篇讲 `BaseService` 抽象、`BaseLLMComplexBlockProcessor` 的线程池、`LLMSimpleBlockMetaProcessor` 的批量并发、`_get_retry_delay` 的重试解析；渲染配置那篇讲 `CONTENT_REF_RE` 拼装、`Markdownify.convert_table` 的 colspan/rowspan 网格、`assign_config`/`ConfigCrawler`/`ConfigParser` 的配置链。

## 关键取舍

**源码事实：** `marker/converters/pdf.py`（227 行）的 `PdfConverter.__init__` 在未指定 mode 时按 `settings.TORCH_DEVICE_MODEL == "cuda"` 选 `balanced` 或 `fast`，`no_ocr` 置 `disable_ocr=True`，`vllm/surya/accurate` 置 `force_ocr=True`；`default_processors` 列了 27 项（含 `DocumentTOCProcessor` 两次）。`marker/builders/document.py`（127 行）`lowres_image_dpi=96`、`highres_image_dpi=192`，`highres_block_types` 含 Table/Form/TableOfContents/Equation/ChemicalBlock 五类。`marker/builders/line.py`（677 行）`score_text_garble` 以 0.5 为「坏文本」门槛，`has_non_latin_script` 对 CJK（cjk>=8）直接判真。`marker/builders/ocr.py`（750 行）`ocr_full_page=True`，注释称整页 OCR 在 llama.cpp 上约快 7 倍。

**架构推论：** 页级路由本质是「用便宜的确定性启发式决定是否调用昂贵的 VLM」，把成本压到只花在坏页上。

**架构推论：** 「树 + 占位符」让渲染与结构解耦——`assemble_html` 只发引用，具体 HTML 由各 Block 子类决定。

**架构推论：** 配置反射让 27 个处理器/6 个 builder 的属性自动变成 CLI 选项，但代价是「配置面」完全由注解驱动，注解写错就静默失效。

**而有一处主核明显更强：「路由决策要可观测、可重放」。** marker 的 `detect_bad_ocr`/`score_text_garble` 只在内存里判定，跑完不留痕；主核有 `db_blob_page_reads`/`db_vec_page_reads`/`db_graph_reads` 这类诊断计数器，能事后证明「少读了」。

对 agent 工程最直接的价值有五条。其一，**「便宜判定门控昂贵调用」**：先启发式过滤再调模型。其二，**「树 + 引用渲染」**：结构化输出用引用占位。其三，**「配置单一来源」**：注解驱动配置。其四，**「按需加载重资源」**：高清图/模型延迟渲染。其五，**「决策要可观测」**：路由结果要能留痕回放。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `marker/converters/pdf.py` | `PdfConverter` / `build_document` | 四段管线装配（227 行） |
| `marker/providers/registry.py` | `provider_from_filepath` | 格式后端选择（83 行） |
| `marker/builders/line.py` | `LineBuilder` / `score_text_garble` | 页级 OCR 路由（677 行） |
| `marker/builders/ocr.py` | `OcrBuilder` | 整页 OCR 与单块修补（750 行） |
| `marker/schema/registry.py` | `BLOCK_REGISTRY` | 块类型注册表（93 行） |
| `marker/processors/table.py` | `TableProcessor` | 表格重建与 OCR 兜底（314 行） |
| `marker/renderers/markdown.py` | `MarkdownRenderer` | Markdown 输出（328 行） |
| `marker/config/crawler.py` | `ConfigCrawler` | 反射配置面（114 行） |

## 参考

- [marker 源码仓库](https://github.com/datalab-to/marker)
- [marker 文档](https://marker.datablab.to/)
- [marker 论文（arXiv:2409.04838）](https://arxiv.org/abs/2409.04838)
- [Surya OCR / 布局模型](https://github.com/datalab-to/surya)

## 与主核 / AI 的关系

marker 与主核（多模态数据库内核）在五个核心问题上给出同构的答案——**这五个同构点恰好是本组 10 篇机制页的骨架**。

**其一，结构化中间表示是一等对象。** marker 把「文档结构」提升为 `Document`/`PageGroup`/`Block` 树，主核把「图/向量/全文/时序」提升为独立模态而非关系的特殊类型（`db.h` 里各模态有独立 API 与 RID 空间）。

**其二，页级路由是代价决策。** `LineBuilder.score_text_garble` 用便宜启发式决定是否调昂贵 VLM，与 `EXPLAIN ANALYZE` 用代价选执行路径同构——但 marker 没有执行计划视图，不能事后解释。

**其三，注册表与能力协商。** `BLOCK_REGISTRY` + `override_map` 让块类型可替换，与 SPI 访问方法注册、`DB_E_NOTSUP`（「这张表/这个索引没这个能力」）同构。

**其四，配置反射与来源。** `ConfigCrawler` 把注解反射成 CLI，`assign_config` 支持 `ClassName_attr` 类级覆盖，与 `pg_settings.source` 的配置来源意识同构。

**其五，质量与成本要可观测。** marker 有 `table_stats`、`BlockMetadata.llm_tokens_used` 等计数，但只在进程内；主核把 `db_blob_page_reads` / `db_vec_page_reads` / `db_ft_page_reads` / `db_graph_reads` 做成公开 API——**「少读了、花了多少、为什么这样跑」必须能事后回答**。

**对 AI 工程，marker 的五个机制直接可用。** 其一，**四段管线**（provider/builder/processor/renderer）让每段可替换。其二，**便宜判定门控昂贵模型**。其三，**树 + 引用渲染**让结构与输出解耦。其四，**属性注解即配置面**。其五，**成本要能归因到最小单元**（块级 token 计数）。
