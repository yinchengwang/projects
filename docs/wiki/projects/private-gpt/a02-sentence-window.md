---
project: private-gpt
feature: sentence-window
title: 句子窗口与结构树切分
page_type: feature
schema_version: 1
refs:
  - path: private_gpt/components/ingest/transformations/sentence_tree_node_parser.py
    symbols: [SentenceTreeNodeParser, TokenTextSplitterWithoutStripping, DEFAULT_WINDOW_SIZE, DEFAULT_WINDOW_METADATA_KEY, DEFAULT_OG_TEXT_METADATA_KEY, split_by_sentence_tokenizer_internal, contains_arabic, _parse_nodes]
  - path: private_gpt/components/ingest/transformations/markdown_to_tree_transform.py
    symbols: [MarkdownTreeNodeParser, _find_parent_for_level, _parse_table]
---
## 一句话职责

先把 markdown 解析成带层级关系的文档树，再对每个叶子文本节点按句子切成 ChunkNode 并保留父子/前后关系，让检索粒度落在句子而上下文仍可回溯。

## 机制是什么

**private-gpt 的切分有两层：结构树化 + 句子切分。** 第一层 `MarkdownTreeNodeParser` 用 `mistune.create_markdown(renderer=HTMLRenderer(), plugins=["strikethrough","table"])` 把 markdown 渲染成 HTML，再用 BeautifulSoup 遍历 Tag，按标题层级维护一个 `section_stack`，`_find_parent_for_level(level)` 不断 pop 掉 `header_level >= level` 的 section，返回当前应当挂载的父节点——**标题层级直接变成树结构**。表格单元走 `_parse_table`，把 `<th>/<td>` 的 inner HTML 转成 inline markdown（`_convert_cell_to_markdown`），再交给 `DataFramePreprocessor(try_cast_to_numeric=True, try_cast_to_datetime=True)` 做类型推断。**docstring 特别强调表格单元格不走 `MarkdownHelper.sanitize_markdown`，因为后者会剥掉粗体/斜体标记，而表格里必须保留**。

**第二层 `SentenceTreeNodeParser` 是「句子窗口」的核心。** 模块顶部定义了三个常量：`DEFAULT_WINDOW_SIZE = 3`、`DEFAULT_WINDOW_METADATA_KEY = "window"`、`DEFAULT_OG_TEXT_METADATA_KEY = "original_text"`。**「检索用句子、生成用窗口」正是靠 `window` 与 `original_text` 两个 metadata key 实现**，与 kotaemon 的句子窗口同构，但 private-gpt 的实现多了一层「文档树」：切句是在树的叶子节点上递归进行的（`generate_chunks_in_tree`），切出的 `ChunkNode` 作为子节点挂回原 `TextNode`，并 `cloned_node.parent = node`。

**分句器有语言感知的回退。** `split_by_sentence_tokenizer_internal` 先调 NLTK 的 `PunktSentenceTokenizer`（经 `split_by_sentence_tokenizer_internal` 包装），若 `contains_arabic(text)`（检查前 50 字符是否有 1536–1791 区间的阿拉伯字符）为真，则额外用正则 `r"(?<=[\.!\?責])\s+"` 切一遍，**取句子数更多的那个结果**——这是针对 NLTK 对阿拉伯文切分不佳的补救。

**超长句子有兜底 splitter。** `TokenTextSplitterWithoutStripping._merge` 复刻了 LlamaIndex 的「加到超限就另起一块并保留 overlap」逻辑：当 `cur_len + split_len > chunk_size` 时结束当前块，然后在 `while cur_len > self.chunk_overlap or cur_len + split_len > chunk_size` 里逐个 pop 首元素直到满足约束；`from_defaults` 里 `chunk_size=int(embed_context_window * 0.9)`、`chunk_overlap=0`，注释解释「chunk size 取上下文窗口的一半以容纳 metadata」「overlap 设 0 避免同一内容存进多个块」。

## 怎么实现的

**`SentenceTreeNodeParser.from_defaults` 负责装配**：`sentence_splitter = sentence_splitter or split_by_sentence_tokenizer()`；`embedding_component = get_global_injector().get(EmbeddingComponent)`，取 `embed_context_window` 来构造 `fallback_text_splitter`；`id_func` 默认用 LlamaIndex 的 `default_id_func`。**这里能看到 DI 容器的实际用途——切分器在构造期主动向 injector 要 embedding 配置**。

**`_parse_nodes` 的递归是核心。** `generate_chunks_in_tree(node)` 先递归所有 children，然后只处理「是 `TextNode` 且无 children」的叶子；`text = node.text`，空则跳过；`text_splits = self.sentence_splitter(text)`；若有 fallback，则对每个句子再 `fallback_text_splitter.split_text(reduced_text_split)` 并把二维结果 flatten。当 `len(text_splits) > 1` 时把原节点 `node.text = ""`，然后对每个句子 `cloned_node = ChunkNode(**self.copy.deepcopy(node.dict()))`，设置 `cloned_node.id_ = self.id_func(i, node)`、`cloned_node.text = text_chunk`、`cloned_node.parent = node`、`cloned_node.children = []`；metadata 的处理是「若 include_metadata 则 `{**(node.parent.metadata if node.parent else {}), **cloned_node.metadata}`」——**父 section 的 metadata 与块自身 metadata 合并**，随后 `node.add_child(cloned_node)`。

**`MarkdownTreeNodeParser` 的树化同样清晰。** `__call__` 对每个输入节点取 `node.get_content(MetadataMode.NONE)` 后 `parse(markdown, node.metadata)`；`_find_parent_for_level` 用 `while self.section_stack and self.section_stack[-1].metadata.get("header_level", 0) >= level: self.section_stack.pop()` 维护标题栈；`_parse_table` 从已解析的 BeautifulSoup `Tag` 直接取 `<th>/<td>`，**docstring 明确说这是为了避免「序列化成字符串再解析」的重复工作**。

**`TokenTextSplitterWithoutStripping._merge` 的名字点出关键差异**：它不 strip 每个 split，因此保留了原文的空字符结构；超长 split 会打 warning「Got a split of size ... larger than chunk size ...」但仍继续处理。

## 关键取舍

**源码事实：** `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py`（253 行）定义 `DEFAULT_WINDOW_SIZE = 3`、`DEFAULT_WINDOW_METADATA_KEY = "window"`、`DEFAULT_OG_TEXT_METADATA_KEY = "original_text"`；`SentenceTreeNodeParser.class_name()` 返回 `"SentenceWindowNodeParser"`；`_parse_nodes` 的 docstring 原文「Convert N TextNodes into P TextNodes, where P is the number of sentences in the original N TextNodes.」。`from_defaults` 里 `chunk_size=int(embed_context_window * 0.9)`、`chunk_overlap=0`。`private_gpt/components/ingest/transformations/markdown_to_tree_transform.py`（463 行）的 `_convert_cell_to_markdown` docstring 明确「does not run the result through MarkdownHelper.sanitize_markdown, which intentionally strips bold/italic markers for body text - formatting that must be preserved inside table cells.」

**架构推论：** 「先树化再切句」让句子块带上 section 层级语义（metadata 从父节点合并），**比纯文本切句多了结构上下文**。

**架构推论：** 「chunk_size = 0.9 × embed context window」把切分上限和嵌入模型的上下文窗口绑定，但**窗口 metadata 的 3 句大小是硬编码常量**，没有随之调整。

**架构推论：** 「阿拉伯文取更多句子的切法」是**基于启发式的语言适配**，不是完整的多语言分句方案——遇到其他语言仍回落到 NLTK。

**架构推论：** 「overlap = 0」避免了重复存储，但**跨块的语义连续性只能靠父子关系维持**，检索孤立句子时可能丢失上下文。

**而有一处主核明显更强：「索引键与使用视图应当解耦且可验证」。** private-gpt 把句子写进向量索引、把窗口信息放 metadata，**但「检索到的句子是否真的来自该窗口」没有约束**；PG 的 `CREATE INDEX ... INCLUDE` 与 heap tuple 的 TID 是物理绑定的，`EXPLAIN ANALYZE` 还能验证是否走了索引。

对 agent 工程最直接的价值有五条。其一，**「先建结构再切块」**：agent 的知识块应保留层级关系。其二，**「检索粒度与上下文粒度分离」**：句子检索、窗口生成。其三，**「分句要有语言适配」**：至少识别明显的语言特征。其四，**「超长单元要有兜底 splitter」**：防止单句撑爆上下文。其五，**「结构信息要在切块时注入」**：父子 metadata 合并是现成模板。**

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `SentenceTreeNodeParser` | 树叶子节点按句切块 |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `TokenTextSplitterWithoutStripping` | 超长句兜底切分 |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `DEFAULT_WINDOW_SIZE` | 窗口大小常量（3） |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `DEFAULT_WINDOW_METADATA_KEY` | window metadata key |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `DEFAULT_OG_TEXT_METADATA_KEY` | original_text metadata key |
| `private_gpt/components/ingest/transformations/sentence_tree_node_parser.py` | `_parse_nodes` | 递归生成 ChunkNode |
| `private_gpt/components/ingest/transformations/markdown_to_tree_transform.py` | `MarkdownTreeNodeParser` | markdown → 结构树 |
| `private_gpt/components/ingest/transformations/markdown_to_tree_transform.py` | `_find_parent_for_level` | 标题栈维护层级 |

## 参考

- [private-gpt 源码仓库](https://github.com/zylon-ai/private-gpt)
- [private-gpt 句子窗口源码](https://github.com/zylon-ai/private-gpt/blob/main/private_gpt/components/ingest/transformations/sentence_tree_node_parser.py)
- [LlamaIndex SentenceWindowNodeParser 文档](https://docs.llamaindex.ai/en/stable/examples/node_postprocessor/SentenceWindowRetriever/)

## 与主核 / AI 的关系

private-gpt 的句子窗口切分与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**检索粒度与使用粒度必须分离且可回溯**」这个问题上同构。

**「句子检索、窗口生成」在主核里有精确对应：PG 的 B-tree 索引与堆表行。** 索引键（句子）用来定位，TID 指向堆表里的完整行（窗口上下文）——**「索引用于找、堆表用于用」**。private-gpt 用 `window` / `original_text` 两个 metadata key 实现同样的解耦，但**没有物理级的绑定保证**。

**「父子关系保留上下文」在主核里有对应：PG 的 `INCLUDE` 索引列与非键列。** 索引项可附带额外列以避免回表，类似 ChunkNode 的 parent 引用。

**「metadata 从父 section 合并」在主核里有对应：`pg_attribute.attstattarget` 的继承与表继承（`INHERITS`）。** **结构信息随层级传递**是共同纪律。

**「chunk_size 绑定 embed context window」在主核里有对应：`toast` 阈值与 `pg_settings` 的 `max_index_tuple_size`。** **存储单元大小要受系统参数约束**，private-gpt 用 0.9 倍窗口做硬编码约束，PG 用配置表。

**而有一处主核明显更强：「索引键与使用视图应当解耦且可验证」。** PG 的索引项与堆行通过 TID 物理绑定，`EXPLAIN ANALYZE` 可验证执行路径；private-gpt 的窗口只是 metadata 字符串，**「检索句子是否真属于该窗口」没有校验**。

对 agent 工程最直接的价值有五条。其一，**「先建结构再切块」**：保留层级。其二，**「检索粒度与上下文粒度分离」**：句子检索、窗口生成。其三，**「分句要有语言适配」**：识别明显语言特征。其四，**「超长单元要有兜底 splitter」**：防止撑爆上下文。其五，**「结构信息要在切块时注入」**：父子 metadata 合并是模板。**
