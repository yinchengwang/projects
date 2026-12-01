---
project: qanything
feature: pdf-parse
title: PDF 版面解析与多层分块
page_type: feature
schema_version: 1
refs:
  - path: qanything_kernel/utils/parse_pdf.py
    symbols: [pdf2paras, process_1_block, merge_conj_short_paras, paras2chunks, save_chunks_to_db]
---
## 一句话职责

把 PDF 版面解析服务返回的层级 JSON（pages→sections→columns→blocks→paragraphs→lines→words）变成可检索的 chunk，并在入库时同时写出原始块、前后扩展块、`VIRT-` 虚拟合并块与 `SUB-` 句级子块，实现「检索粒度」与「生成粒度」的分离。

## 机制是什么

**QAnything 对 PDF 的处理不是「抽文本再定长切」，而是先把版面解析服务的结构化结果还原成段落，再做多粒度的索引扩张。** 源码顶部注释把目标写得很清楚：`# [20231102][deprecated] 新规则：对于一个 block 内的文本，就合成为一个大块，给到前后端的就是一整块文本`——**一个 block 一个段落，不再保留 paragraph 的细碎概念**。

机制分三层：

- **版面层（`pdf2paras` / `process_1_block`）**：遍历 `pages/sections/columns/blocks`。`section_type` 不在 `["TEXTBOX", "NORMAL"]` 的直接跳过；`blockType == "REFERENCE"` 的也跳过——源码注释直言「一旦遇到了参考文献，就直接中止后续的解析。避免大量参考文献被解析为正文，搞一大堆chunk出来干扰摘要」。
- **段落层（`merge_conj_short_paras`）**：把 token 数 `< 200` 的短段落（`para_too_short_and_need_merge` 用 `num_tokens_from_messages([para_dict['text']]) < 200` 判定）在全局范围再合并一轮，且要求 `chunk_type` 相同（`chunk_types_compatiable_to_merge`），合并后总长不得超过 `MAX_TOKENS_FOR_CHUNK_SUMMARY_GEN` 与 `MAX_CHARS_FOR_CHUNK_TRANSLATION`。
- **索引层（`save_chunks_to_db`）**：同一个逻辑段落被写成四种形态——`real_text`（原文）、`enriched_text`（前后各两段拼出的上下文）、`VIRT-`（多个相邻块贪心合并的虚拟块）、`SUB-`（按句切成 1/2/3 句的子块）。**检索时命中哪一种，喂给 LLM 的内容完全不同**。

**这是「一次解析、多种检索视图」的典型实现**：块级视图给前端渲染，虚拟块视图提高长问题召回，句级子块提高短问题精确命中，扩展视图给生成阶段提供上下文。

## 怎么实现的

`process_1_block` 里藏着几个很有「论文 PDF 味道」的细节：

**第一，`splicing_info` 的跨栏拼接。** `splicing_info` 是逗号分隔的四个下标 `_a, _b, _c, _d`，源码用它定位 `jr["pages"][_a]["sections"][_b]["columns"][_c]["blocks"][_d]`。但作者加了特判 `check_next_block_valid_for_block_concat_by_splicing_info`：如果下一个 block 的第一行文本 `strip().lower().startswith("abstract")`，就取消拼接——注释解释了原因：「发现奇怪的现象：论文的Abstract往往会被拼接到前面的作者信息后面。这里加个特判吧」。

**第二，连字符与字号的空格规则。** `extract_paras_text_from_1_block` 处理 word 时，若 `word_text` 长度大于 1 且以 `-` 结尾并且是行内最后一个词，就去掉这个 `-`（英文换行断词复原）。遇到 `hasSpaceAfter` 时不是无脑加空格：如果当前词是单个大写字母、下一个词也全大写，就比较两者 `fontSize`——`next_word_first_char_font_size / cur_char_font_size < 0.95` 时判定为「同一个词」，不加空格，否则加空格。注释把判定逻辑写得非常具体：「如果相邻俩大写单词的字号一致，甚至后继单词字号还大于前驱字号，说明这俩不是一个词，需要插入空格」。

**第三，中文空格清理。** `delete_space_in_Chinese` 就是一行 `re.sub(r'\s?([\u4e00-\u9fa5])\s?', r'\1', text)`——**把汉字两侧因为版面解析产生的空格吃掉**。

**第四，虚拟块与子块的构造（都在 `save_chunks_to_db`）。** 虚拟块只在 `len(chunk_ids) < 1200 and max_page_id <= 40` 时生成——注释说「超过40页的，连VIRT都可以不要了」。对 `MAX_MERGED_CHUNK_LEN_LIST = [100, 200, 300, 500, 1000]` 每个阈值，从每个 chunk 出发贪心向后拼接，超阈值即停；用 `used_orig_chunkids_set` 对 `tuple(merged_chunk_ids)` 去重，生成的虚拟块带 `real_chunk_ids` 反映射回原始块。子块只在 `len(chunk_ids) < 2000 and max_page_id <= 100` 时生成——注释解释了「传一本几百页的书的话，下面的 SUB 段落就他妈得有上万个，那 embedding 得算好久好久」。每个子块有 `enriched_text`（前后两段）与 `real_chunk_ids`，按句切成 1 句、2 句、3 句三种粒度，`SUB-{n}-{orig_chunk_id}` 命名。最后 `redis_client.set(str((doc_id, 'TEXT_CHUNK_IDS')), ...)` 把所有形态的 chunk id 汇总，`redis_client.set(doc_id, json.dumps(chunks))` 把全文也存进 Redis。

**第五，`paras2chunks` 的 summary 状态机。** 第一个 `chunk_type == "title"` 保持 `title`，后续 title 变 `h1`；`summary_status = 0 if (chunk_type in ("title", "h1")) else 1`——注释定义「0 表示不用做总结；1 表示需要总结，还没总结；2 表示已经有总结」。

## 关键取舍

**源码事实：** `qanything_kernel/utils/parse_pdf.py`（933 行）中，`pdf2paras` 在遍历 block 时用 `if block['blockType'] == "REFERENCE": continue`，注释写「避免大量参考文献被解析为正文，搞一大堆chunk出来干扰摘要」；`para_too_short_and_need_merge` 以 `num_tokens_from_messages([para_dict['text']]) < 200` 为阈值；`if_merged_paras_len_will_not_exceed_thresh` 用 `MAX_TOKENS_FOR_CHUNK_SUMMARY_GEN` 与 `MAX_CHARS_FOR_CHUNK_TRANSLATION` 双重限制；`save_chunks_to_db` 的条件 `if len(chunk_ids) < 1200 and max_page_id <= 40` 与 `if len(chunk_ids) < 2000 and max_page_id <= 100` 分别控制 VIRT 与 SUB 的生成；`filter_chunks_json` 里有一段注释「为了发布会演示好看(《ReAct》)，临时加个丑陋规则，跳过部分论文的作者信息」。

**架构推论：** 「一层解析、多种检索视图」是对 RAG 召回率/精确率矛盾的直接回应——句级子块解决精确匹配，虚拟块解决跨段语义，enriched_text 解决生成上下文。

**架构推论：** 「按页数/chunk 数设硬阈值」是成本闸门——embedding 计算量与块数线性相关，几百页的书会拖垮入库；这是实用主义而非完备性优先。

**架构推论：** 「发布会演示用的丑陋规则」暴露了工程债——用页面序号与 abstract 位置 heuristic 过滤作者信息，规则脆弱且不可配置。

**架构推论：** `block["processed"] = True` 与 `WATCH_PAGE_IDS = []` 说明这是一个带调试开关的批处理管线，而非纯函数式转换。

**而有一处主核明显更强：「同一份数据的多种物理视图要能被显式管理」。** PG 的 TOAST 对大字段有 `main/compact/external` 多种存储策略并有 `pg_toast` 关系可查，MVCC 的多版本由 `xmin/xmax` 显式记录；QAnything 的 VIRT/SUB/enriched 只是 Redis 里几个 key，`real_chunk_ids` 是手写映射，没有「哪些视图由哪些源块派生、是否一致、何时过期」的元数据。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `qanything_kernel/utils/parse_pdf.py` | `pdf2paras` | 遍历 pages/sections/columns/blocks 产出段落列表 |
| `qanything_kernel/utils/parse_pdf.py` | `process_1_block` | 处理单个 block，含 `splicing_info` 拼接与 REFERENCE 跳过 |
| `qanything_kernel/utils/parse_pdf.py` | `merge_conj_short_paras` | 全局二次合并短段落 |
| `qanything_kernel/utils/parse_pdf.py` | `paras2chunks` | 生成 chunk_id / summary_status |
| `qanything_kernel/utils/parse_pdf.py` | `save_chunks_to_db` | 写 real/enriched/VIRT/SUB 四类块到 Redis |

## 参考

- [QAnything 源码仓库](https://github.com/netease-youdao/QAnything)
- [QAnything 源码：parse_pdf.py](https://github.com/netease-youdao/QAnything/blob/master/qanything_kernel/utils/parse_pdf.py)
- [LangChain RecursiveCharacterTextSplitter 文档](https://python.langchain.com/docs/how_to/recursive_text_splitter/)
- [PostgreSQL TOAST 文档](https://www.postgresql.org/docs/current/storage-toast.html)

## 与主核 / AI 的关系

多层分块与主核（多模态数据库内核，`engine/db/`，PostgreSQL 风格）在「**同一份原始数据要服务多种访问粒度**」这个问题上同构——而 PG 用索引与 TOAST 把这件事做成了可查询的结构。

**「四种 chunk 形态」对应 PG 的「堆表行 + 多种索引」。** `real_text` 是原始行，`VIRT-` / `SUB-` 像在不同列上建的索引——**「索引键用于找、堆表行用于用」**。但 QAnything 的四种形态都是 Redis 里的平级 key，**没有「这是索引、这是主数据」的级别区分**；PG 的 `pg_index.indisprimary` / `indisvalid` 能回答「谁是主、索引是否可用」。

**「real_chunk_ids 反映射」对应 PG 的 `ctid`。** 虚拟块/子块通过 `real_chunk_ids` 指回原始块，像索引项通过 `ctid` 指回堆元组。但 PG 的 `ctid` 由系统维护、随 VACUUM FULL 变化有一致语义，QAnything 的映射是手写 JSON，**篡改或遗漏无从校验**。

**「按页数设硬阈值」对应 PG 的 TOAST 策略与 `SET STORAGE`。** PG 允许对列设 `main/extended/external/plain`，把大值移到 TOAST 表；QAnything 用 `max_page_id <= 40/100` 这种魔法数直接放弃生成，**是成本考量但没有等价的「存储策略可配置」能力**。

**「摘要状态机 summary_status」对应 PG 的 `pg_index.indisready` / `indisvalid` 状态位。** 都是「构建到哪一步了」的标记，但 PG 的状态可由 `pg_stat` 视图查询，QAnything 的状态只在 chunk JSON 里躺着。

**而有一处主核明显更强：「视图的派生关系与一致性要能被查询和维护」。** PG 有 `pg_depend` 记录对象依赖、有 `VACUUM FULL` 重建堆与索引、有 `REINDEX` 重建索引；QAnything 的 VIRT/SUB 块一旦源文档更新，没有现成机制说「哪些派生块失效了」。

对 agent 工程最直接的价值有五条。其一，**「检索粒度与生成粒度分离」**：agent 的记忆检索可以用小片段命中、返回大上下文。其二，**「多视图服务同一份数据」**：原始文本、摘要、上下文窗口要显式区分级别。其三，**「派生关系要可追踪」**：agent 从文档派生的 chunk 要记录 `real_chunk_ids` 式的血缘。其四，**「成本闸门要显式」**：按文档规模决定生成多少索引视图，避免 embedding 爆炸。其五，**「启发式规则要标注为债」**：像「跳过作者信息」这种发布会规则，要明确标记以便后续替换。
