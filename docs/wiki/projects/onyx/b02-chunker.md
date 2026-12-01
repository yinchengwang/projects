---
project: onyx
feature: chunker
title: 句子切块与大块合并
page_type: feature
schema_version: 1
refs:
  - path: backend/onyx/indexing/chunker.py
    symbols: [Chunker, generate_large_chunks, CHUNK_OVERLAP, get_metadata_suffix_for_document_index, chunk_token_limit, MAX_METADATA_PERCENTAGE]
---
## 一句话职责

用句子级切分器把文档切成 token 上限内的 chunk，并在每个 chunk 上拼「标题前缀 + 元数据后缀」，同时按需产出 multipass 大块。

## 机制是什么

**切块看似只是「按长度切」，但 onyx 的 `Chunker` 里塞了三层判断**，每一层都是被真实数据打出来的。

**第一层是「切分粒度选句子，不选定长字符」**。`Chunker` 依赖 `chonkie.SentenceChunker`，并用同一套 `chunk_size` / `chunk_overlap` / `return_type="texts"` 参数构造三个切分器：`blurb_splitter`（摘要/标题用）、`chunk_splitter`（正文用）、`mini_chunk_splitter`（multipass 才建）。**句子级切分的好处是 chunk 边界落在句号上，代价是单个 chunk 的 token 数会略小于上限**——onyx 接受这个代价。

**第二层是「标题与元数据的预算」**。源码里两个常量把取舍说得很直接：

```python
# Not supporting overlaps, we need a clean combination of chunks and it is unclear if overlaps
# actually help quality at all
CHUNK_OVERLAP = 0
# Fairly arbitrary numbers but the general concept is we don't want the title/metadata to
# overwhelm the actual contents of the chunk
MAX_METADATA_PERCENTAGE = 0.25
CHUNK_MIN_CONTENT = 256
```

`CHUNK_OVERLAP = 0` 是一处**反直觉的取舍**：多数 RAG 系统会设 10%~20% 重叠以缓解「句子被切断」。onyx 的注释直说「不清楚重叠对质量是否有帮助」，且**重叠会让 chunk 的拼合不再干净**——而 onyx 需要按 `chunk_id` 相邻合并成 section（见 d01），重叠会破坏那个前提。

`MAX_METADATA_PERCENTAGE = 0.25` 是一道硬闸：元数据后缀若占满 `chunk_token_limit * 0.25`，就整段丢掉元数据（`metadata_suffix_semantic = ""`），只保留正文。**元数据是辅助信号，不能挤压正文**。

**第三层是「contextual RAG 的预留空间」**。`DEFAULT_CONTEXTUAL_RAG_RESERVED_TOKENS` 的注释写：

```
# Tokens reserved per chunk for the contextual-RAG doc summary + chunk context.
# Single source of truth — the reindex port reuses it to mirror indexing budgets.
```

计算方式是 `MAX_CONTEXT_TOKENS * (int(USE_CHUNK_SUMMARY) + int(USE_DOCUMENT_SUMMARY))`——**两个布尔开关相加当作倍数**。这行代码极简，但它把「开一项预算就扣一份、开两项扣两份」表达得很干净。

**`Chunker` 还会先判断「整篇文档是否本来就装得下」**：如果 `doc_token_count + title_tokens + metadata_tokens <= chunk_token_limit`，就置 `single_chunk_fits = True`，此时不做 contextual RAG（一整篇只有一个 chunk，给它加摘要没有意义）。**这是一个针对短文档的优化，也避免了对「本来就在上下文里」的文档做无谓的 LLM 调用。**

**`content_token_limit <= CHUNK_MIN_CONTENT` 时还有一次彻底降级**：

```python
if content_token_limit <= CHUNK_MIN_CONTENT:
    # Not enough space left, so revert to full chunk without the prefix
    content_token_limit = self.chunk_token_limit
    title_prefix = ""
    metadata_suffix_semantic = ""
```

**「空间不够就完全放弃前后缀」而不是「截断正文」**——正文是检索的目标，绝不能为了塞标题而截断它。这是切块环节最重要的一条价值判断。

**multipass 是「按块数成组再合并」**。`generate_large_chunks(chunks)` 用 `for idx, i in enumerate(range(0, len(chunks), LARGE_CHUNK_RATIO))` 步进，每组超过一个就 `_combine_chunks(chunk_group, idx)`。合并时会重算 `source_links` 的偏移量：

```python
offset += len(SECTION_SEPARATOR) + len(chunks[i - 1].content)
for link_offset, link_text in (chunks[i].source_links or {}).items():
    merged_chunk.source_links[link_offset + offset] = link_text
```

**这是「合并文本时必须同步平移链接位置」的典型处理**——否则大块里的深链接会指向错位。合并出的块带 `large_chunk_reference_ids=[chunk.chunk_id for chunk in chunks]` 与 `large_chunk_id=large_chunk_id`，**保留「这个大块由哪些小块组成」的反向引用**，供后续扩展上下文时用。

## 怎么实现的

**`get_metadata_suffix_for_document_index` 一次产出两个后缀**：

```python
Returns the metadata as a natural language string representation with all of the keys and values
for the vector embedding and a string of all of the values for the keyword search.
```

语义版是 `"\t{key} - {value}\n"` 逐行拼接，带 `"Metadata:\n"` 抬头；关键词版只是把值用空格连起来。**返回 `(semantic, keyword)` 二元组，两路分开**——因为语义检索要「键值结构可读」，关键词检索只要「词都在」。`include_separator=True` 时各自前面加 `RETURN_SEPARATOR`。

**被忽略的元数据键有统一入口**：`if key in get_metadata_keys_to_ignore(): continue`。**忽略清单来自 `cross_connector_utils.miscellaneous_utils`，是所有连接器共享的一份**，而不是各连接器自己判断。

**token 计数带一个跨切分器共享的缓存**：

```python
sentence_token_counts: dict[str, int] = {}
def token_counter(text: str) -> int:
    count = sentence_token_counts.get(text)
    if count is None:
        count = len(tokenizer.encode(text))
        if (sys.getsizeof(text) <= _TOKEN_COUNT_CACHE_MAX_ENTRY_BYTES
            and len(sentence_token_counts) < _TOKEN_COUNT_CACHE_MAX_ENTRIES):
            sentence_token_counts[text] = count
    return count
```

注释解释了为什么要共享：`# The splitters count the same sentences: the chunk splitter first, then the blurb and mini-chunk splitters on its output. Keep the counts of one document.`——**三层切分器会对同一批句子反复计数，共享一份字典就能省掉重复编码**。缓存还有两道上限（条目数 10000、单条 1024 字节），并且 `_handle_single_document` 开头 `self._sentence_token_counts.clear()` 每篇文档清空——**这是「按文档作用域」的缓存，不是全局缓存**，避免长跑进程无界增长。

**`chunk(documents)` 是薄循环 + 心跳**：

```python
for document in documents:
    if self.callback and self.callback.should_stop():
        raise RuntimeError("Chunker.chunk: Stop signal detected")
    chunks = self._handle_single_document(document)
    final_chunks.extend(chunks)
    if self.callback:
        self.callback.progress("Chunker.chunk", len(chunks))
```

**心跳在每篇文档之间检查一次**——这是让「停止索引」能在秒级生效的机制。**抛 `RuntimeError` 而不是返回部分结果**，保证「被停止的批次」不会以「部分成功」的假象写进索引。

**`enable_contextual_rag` 与摘要开关的一致性在构造函数里就校验**：

```python
if enable_contextual_rag and not (USE_CHUNK_SUMMARY or USE_DOCUMENT_SUMMARY):
    raise ValueError(
        "Contextual RAG requires at least one of chunk summary and document summary enabled"
    )
```

**这是「配置组合必须自洽」的早起校验**：两个开关全关时开 contextual RAG 是矛盾的，与其跑到切块时算出 `context_size = 0` 再悄悄退化，不如在构造时就报错。

**`_handle_single_document` 里还留着一条针对 Gmail 的调试分支**：

```python
# Specifically for reproducing an issue with gmail
if document.source == DocumentSource.GMAIL:
    logger.debug("Chunking %s", document.semantic_identifier)
```

**这是留在生产代码里的问题复现线索**——不优雅，但它说明「线上问题被日志复现过」比「代码整洁」更重要一层。

## 关键取舍

**源码事实：** `backend/onyx/indexing/chunker.py`（332 行）定义 `class Chunker`、函数 `generate_large_chunks`、`_combine_chunks`、`get_metadata_suffix_for_document_index`、`Chunker._handle_single_document`、`Chunker.chunk`。模块常量原文：`CHUNK_OVERLAP = 0` 及其注释 `# Not supporting overlaps, we need a clean combination of chunks and it is unclear if overlaps actually help quality at all`；`MAX_METADATA_PERCENTAGE = 0.25` 与注释 `# Fairly arbitrary numbers but the general concept is we don't want the title/metadata to overwhelm the actual contents of the chunk`；`CHUNK_MIN_CONTENT = 256`；`DEFAULT_CONTEXTUAL_RAG_RESERVED_TOKENS = MAX_CONTEXT_TOKENS * (int(USE_CHUNK_SUMMARY) + int(USE_DOCUMENT_SUMMARY))`；`# Tokens reserved per chunk for the contextual-RAG doc summary + chunk context. Single source of truth — the reindex port reuses it to mirror indexing budgets.`；`_TOKEN_COUNT_CACHE_MAX_ENTRIES = 10_000`、`_TOKEN_COUNT_CACHE_MAX_ENTRY_BYTES = 1024`。三个切分器分别是 `blurb_splitter` / `chunk_splitter` / `mini_chunk_splitter`（后两者条件构造）。降级分支原文 `if content_token_limit <= CHUNK_MIN_CONTENT: # Not enough space left, so revert to full chunk without the prefix`。`generate_large_chunks` 用 `range(0, len(chunks), LARGE_CHUNK_RATIO)`，`_combine_chunks` 平移 `source_links` 并写 `large_chunk_reference_ids`。`chunk()` 在每篇之间 `if self.callback and self.callback.should_stop(): raise RuntimeError("Chunker.chunk: Stop signal detected")`。

**架构推论：** `CHUNK_OVERLAP = 0` 是**为了下游「按 chunk_id 相邻合并成 section」而主动牺牲检索冗余**。这是一处典型的跨机制权衡：单看检索，重叠能提召回；看整条流水线，重叠会破坏合并语义。取舍必须写在常量旁，否则后人会「顺手优化」加回重叠，把 section 合并搞坏。

**架构推论：** 元数据占比硬闸 `0.25` 配上「超限整段丢掉」的极端处理，是**把「辅助信号不得压倒主信号」做成代码**。这比「截断元数据到 25%」更果断——截断后的半截键值往往没有语义，不如不要。

**架构推论：** contextual RAG 的 token 预算用 `int(bool) + int(bool)` 计算，是**用算术表达配置组合**。极简，但也意味着「开关越多，预算扣得越多」的语义被写死在表达式里；新增第三种富化时必须同步改这一行，否则预算不扣。

**架构推论：** token 计数缓存按文档清空、按字节数限条目，是**把「缓存生命周期 = 一篇文档」写进代码**。这既省了跨文档重复编码，又保证缓存不会随进程长跑膨胀——这是「局部缓存优于全局缓存」的一个范本。

**架构推论：** 停止信号用 `raise` 而不是 `return`，是**把「用户主动停止」当成异常状态**。返回的半批 chunk 一旦进了索引，外部会以为这批完成了；抛异常迫使调用方把整批标记为中止。

**而有一处主核明显更强：「切分边界要能被解释和复现」。** onyx 的 chunk 边界由 `SentenceChunker` 决定，日志里只有一句 `logger.debug("Chunking %s", document.semantic_identifier)`；**主核的 `EXPLAIN ANALYZE` 会把每一行来自哪个索引、用了什么条件下推都打出来**，任何一次切分/访问路径都能复现。

对 agent 工程最直接的价值有五条。其一，**「局部优化要服从下游不变量」**：重叠能提召回但会破坏 section 合并，这种交叉影响必须写在常量注释里。其二，**「辅助信息不得压倒主信号」**：元数据超预算就整段丢，比截断更好。其三，**「配置组合用算术表达时要把单一来源写清」**：预算计算集中一处，新增能力必须同步改。其四，**「缓存作用域要跟业务对象一致」**：按文档清空的 token 缓存比全局 LRU 更稳。其五，**「取消要抛异常，不要返回部分结果」**：agent 的批量工具调用被中断时，宁可整批标中止，不可留下半成功状态。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `backend/onyx/indexing/chunker.py` | `Chunker` | 句子切块主类（332 行），含三层预算判断与心跳 |
| `backend/onyx/indexing/chunker.py` | `Chunker.chunk` | 批量切块循环，每篇检查停止信号并上报进度 |
| `backend/onyx/indexing/chunker.py` | `_handle_single_document` | 单文档：标题/元数据预算、contextual RAG 预留、降级 |
| `backend/onyx/indexing/chunker.py` | `get_metadata_suffix_for_document_index` | 一次产出语义版与关键词版两个元数据后缀 |
| `backend/onyx/indexing/chunker.py` | `generate_large_chunks` | multipass 大块分组生成 |
| `backend/onyx/indexing/chunker.py` | `_combine_chunks` | 合并小块、平移 source_links、写反向引用 |
| `backend/onyx/indexing/chunker.py` | `CHUNK_OVERLAP` / `MAX_METADATA_PERCENTAGE` | 零重叠与元数据 25% 上限两条核心取舍 |

## 参考

- [onyx 源码仓库](https://github.com/onyx-dot-app/onyx)
- [onyx 源码：chunker.py](https://github.com/onyx-dot-app/onyx/blob/main/backend/onyx/indexing/chunker.py)
- [chonkie 句子切分库](https://github.com/chonkie-ai/chonkie)
- [RAG 切分策略综述](https://arxiv.org/abs/2407.21059)

## 与主核 / AI 的关系

`Chunker` 与主核 `engine/db/` 在「**如何把一条大记录切成可索引的物理单元，并维护单元间的反向引用**」上同构。

**chunk 与 KV block / 堆表页。** onyx 把文档切成 `chunk_token_limit` 内的 chunk，等价于 PG 把行放进 8KB 页块。差别是 PG 的页边界由块大小与 TOAST 规则决定、完全可预测；onyx 的边界由句子语义决定，只能靠 tokenizer 复现。

**`large_chunk_reference_ids` 与索引的 TID。** 大块保留「由哪些小块组成」的反向引用，等价于 PG 二级索引里指向堆表 TID 的指针。两者都让「从一个逻辑单元找回物理单元」可行——onyx 用它扩展上下文，PG 用它回表。

**零重叠与 `VACUUM FULL` 的页整理。** onyx 拒绝重叠以保持 chunk 可干净合并，等价于主核做页重组时不复制内容。两者都把「物理单元的可组合性」放在局部优化之上。

**元数据后缀双版本与 `pg_settings.source`。** onyx 为同一份元数据产出语义版与关键词版，对应 PG 把「当前值」「来源」「默认值」分别存在系统视图的不同列里。**同一事实、两种视图**是两者共同的模式。

**停止信号与 `pg_locks` 的可观测性。** onyx 的 `should_stop()` 是唯一能中止切块的开关，但它自己不可查询；主核的锁与等待事件在 `pg_stat_activity` / `pg_locks` 里随时可查。

**对 agent 的启示。** 其一，切分策略的下游不变量比局部召回率更重要，取舍要写进常量注释；其二，auxiliary 信息超预算整段丢弃；其三，配置组合导致的预算扣减集中单一来源；其四，缓存生命周期对齐业务对象；其五，取消操作用异常而非部分返回——agent 的文档处理管线被中断时，应当整批标失败而不是留下半成品。
