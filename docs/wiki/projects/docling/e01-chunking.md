---
project: docling
feature: chunking
title: 分块选项与层级分块
page_type: feature
schema_version: 1
refs:
  - path: ./docling/datamodel/service/chunking.py
    symbols: [ChunkingExportOptions, ChunkerType, BaseChunkerOptions, HierarchicalChunkerOptions, HybridChunkerOptions]
---
## 一句话职责

为「把 `DoclingDocument` 切成可供检索/嵌入的片段」定义服务层选项契约：区分层级分块与混合分块两种策略，把表格/图片序列化方式、是否保留原文、token 上限、tokenizer 选择、同级小块合并等策略变成可校验的 pydantic 模型，供服务接口和工厂在创建具体 chunker 时消费。本模块只定义「怎么配」，不执行切分。

## 机制是什么

`chunking.py` 只有 102 行，但每一行都在收敛策略。`ChunkingExportOptions` 只有一个字段 `include_converted_doc: bool = False`，docstring 是「Export options for the response of the chunking task」——它控制分块响应里是否附带转换后的完整文档，默认不带，避免大文档被重复传输。

`ChunkerType(str, enum.Enum)` 只有两个值：`HIERARCHICAL = "hierarchical"` 与 `HYBRID = "hybrid"`。注释写明「Choice of the chunkers available in Docling」。这是什么意思？层级分块按文档树结构切（每个节点成为一个块），混合分块在此基础上再用 tokenizer 的 token 预算做拆分/合并。

`BaseChunkerOptions` 的字段全部带 `Annotated[..., Field(description=...)]`，描述本身就是策略说明：

- `chunker: ChunkerType` —— 必填，选策略；
- `use_markdown_tables: bool = False` —— description 说「Use markdown table format instead of triplets for table serialization」，即表格是序列化成 Markdown 表格还是三元组文本；
- `use_markdown_images: bool = False` —— description 说开启后「Enable image serialization and image references inside chunks」且「adds a `has_image` field to chunk metadata」；
- `image_placeholder: str = "![IMAGE]"` —— 图片序列化关闭时用来引用图片的占位文本；
- `include_raw_text: bool = False` —— description 说「Include both raw_text and text (contextualized) in response. If False, only text is included」，即区分「原文」与「带上下文的增强文本」。

两个子类用 `Literal` 把 `chunker` 字段钉死：`HierarchicalChunkerOptions.chunker: Literal[ChunkerType.HIERARCHICAL] = ChunkerType.HIERARCHICAL`，`HybridChunkerOptions.chunker: Literal[ChunkerType.HYBRID] = ChunkerType.HYBRID`。这是 pydantic 的判别式写法：子类实例不可能选错策略，工厂看到一个 `chunker` 值就能确定选项类型。

`HybridChunkerOptions` 另加三个字段：`max_tokens: Optional[int] = None`，description 说「When left to none, the value is automatically extracted from the tokenizer」；`tokenizer: str = "sentence-transformers/all-MiniLM-L6-v2"`，examples 里给出 `Qwen/Qwen3-Embedding-0.6B`；`merge_peers: bool = True`，description 是「Merge undersized successive chunks with same headings」。文件末尾 `ChunkingOptionType = HybridChunkerOptions | HierarchicalChunkerOptions` 是一个 union，供工厂做类型分发。

## 怎么实现的

这个模块说到底是一份**策略 schema**，但它的设计选择很有代表性。

第一，所有策略都用 `Field(description=...)` 写了自然语言说明。这些 description 不只是给开发者看的，pydantic 会把它们写进 JSON Schema，服务接口（FastAPI 之类）能直接生成 OpenAPI 文档——**选项定义即接口文档**。`image_placeholder` 的默认值 `"![IMAGE]"` 不是随便选的，它是 Markdown 的图片语法，说明即使不做真实图片序列化，也要在文本里留一个可回收的引用位。

第二，`include_raw_text` 与 `contextualized text` 的区分，把「切出来的原文」和「给嵌入模型看的增强文本」分成两列。这是 RAG 分块的常见需求：检索用带标题上下文的文本，展示或引用时用原文。选项层把这件事做成开关，而不是让 chunker 偷偷丢掉原文。

第三，`max_tokens=None` 时「automatically extracted from the tokenizer」是一个重要的默认策略——**不要求用户知道 tokenizer 的上下文长度**，由具体 tokenizer 自己报告。这避免了「用户填错 max_tokens 导致块过大被截断」的常见事故。`merge_peers=True` 则是另一个默认值：同标题下的连续小块默认合并，减少碎片化检索单元。

第四，`use_markdown_tables` 的 description 明确说「instead of triplets for table serialization」，说明 Docling 有两种表格进入文本的方式：结构化的三元组（更适合保留单元格关系）和 Markdown 表格（更适合人类阅读与某些 embedding 模型）。`use_markdown_images` 与 `image_placeholder` 是图片维度的同类设计——真实引用 vs 占位符。

第五，两个子类的 `Literal` 判别式让 union `ChunkingOptionType` 在反序列化时不会歧义：JSON 里 `"chunker": "hybrid"` 只能落到 `HybridChunkerOptions`。这与 `FormatOption` 子类的 pydantic 校验是同一种工程风格——**类型系统承担分发职责，减少运行时 if-else**。

第六，`ChunkingExportOptions` 虽然只有一个字段，却揭示了一个服务端设计判断：**分块结果默认不回带转换后的整份文档**。分块是为检索/嵌入服务的下游产物，完整 `DoclingDocument` 可能远大于块列表；让 `include_converted_doc` 默认 `False`，避免「为了几个块而把整棵树传回调用方」。只有确实需要在同一响应里做「块 ↔ 原文节点」对照的客户端才打开它。

第七，`use_markdown_images` 与 `image_placeholder` 是一组互补策略：前者打开真实图片序列化并给 metadata 加 `has_image`，后者在关闭时仍然保留一个 `"![IMAGE]"` 占位——**即使不做图片处理，也要让文本里留下「这里原本有图」的事实**。这与 `DoclingDocument` 里图片节点作为一等公民的设计一致：切块可以降级表达，但不能把图片的存在抹掉。

第八，`merge_peers=True` 的默认值和 `max_tokens` 的自动推导合在一起，定义了 hybrid 分块的基本行为：先按标题层级形成块，再把同标题下过小的相邻块合并，最后用 tokenizer 的预算校准大小。**「小块合并」与「大块拆分」是同一个 token 预算问题的两面**，选项层把两面都暴露出来，让调用方能按检索场景调整。

## 关键取舍

**源码事实：** `chunking.py`（102 行）中 `ChunkingExportOptions.include_converted_doc = False`，docstring 是「Export options for the response of the chunking task」；`BaseChunkerOptions.use_markdown_tables` 的 Field description 原文「Use markdown table format instead of triplets for table serialization」；`use_markdown_images` 描述含「adds a `has_image` field to chunk metadata」；`HybridChunkerOptions.max_tokens` 描述「When left to none, the value is automatically extracted from the tokenizer」；`tokenizer` 默认 `"sentence-transformers/all-MiniLM-L6-v2"`；`merge_peers = True` 描述「Merge undersized successive chunks with same headings」。

**架构推论：** `Field(description=...)` 让选项模型同时充当接口文档——**schema 单一来源**，服务层不需要另写一份参数说明。

**架构推论：** `include_raw_text=False` 把「原文」与「上下文增强文本」分开，说明 Docling 认为**增强文本是检索用的派生视图，不能覆盖原文**。

**架构推论：** `max_tokens=None → 从 tokenizer 自动取` 是**「安全默认」**：不让用户填一个可能超出模型能力的数字。

**架构推论：** `Literal` 判别式 + union 让分发由类型系统完成，避免运行时判断散落——与 `FormatOption` 子类的风格一致。

**而有一处主核明显更强：** 主核的 `pg_settings` 有 `source` / `sourcefile` / `sourceline` 字段，能追溯每个配置值来自哪里、何时修改；Docling 的选项模型只有「值 + description」，没有「这个值是谁设的、何时设的、是否被覆盖」的运行时视图。

对 agent 工程的启示有五条。其一，**选项 schema 即接口文档**：用 `Field(description=...)` 让参数自描述。其二，**原文与派生文本分离**：检索增强不能覆盖原始内容。其三，**关键上限自动推导**：别让用户填可能超模型能力的数字。其四，**策略判别用 Literal**：让类型系统承担分发。其五，**配置要可追溯**：agent 的参数来源与覆盖关系应像 `pg_settings.source` 一样可见。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `docling/datamodel/service/chunking.py` | `ChunkingExportOptions` | 分块响应是否附带原文档 |
| `docling/datamodel/service/chunking.py` | `ChunkerType` | hierarchical / hybrid 两种策略 |
| `docling/datamodel/service/chunking.py` | `BaseChunkerOptions` | 表格/图片/原文的共享策略 |
| `docling/datamodel/service/chunking.py` | `HierarchicalChunkerOptions` | 层级分块的 Literal 判别选项 |
| `docling/datamodel/service/chunking.py` | `HybridChunkerOptions` | token 上限、tokenizer、同级合并 |

## 参考

- [Docling 源码仓库](https://github.com/docling-project/docling)
- [分块选项源码](https://github.com/docling-project/docling/blob/main/docling/datamodel/service/chunking.py)
- [Pydantic Field 文档](https://docs.pydantic.dev/latest/api/fields/)
- [PostgreSQL pg_settings 文档](https://www.postgresql.org/docs/current/view-pg-settings.html)

## 与主核 / AI 的关系

分块选项对应主核的 **GUC 参数体系**：`pg_settings` 用 name/setting/source 描述每个可调参数，`ChunkerOptions` 用 pydantic 字段描述每个分块策略。主核能查到参数来源与变更历史，Docling 的选项只有值。

**而有一处主核明显更强：** `pg_settings.source` 区分 default / config file / command line，`ALTER SYSTEM` 可持久化；Docling 的选项对象没有来源追踪。

对 agent 的启示：其一，**schema 自描述**；其二，**原文与增强文本分离**；其三，**上限自动推导**；其四，**Literal 分发**；其五，**配置可追溯**。
