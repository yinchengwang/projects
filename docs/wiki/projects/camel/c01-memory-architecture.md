---
project: camel
feature: memory-architecture
title: 分层记忆架构
page_type: feature
schema_version: 1
refs:
  - path: camel/memories/base.py
    symbols: [AgentMemory, MemoryBlock, BaseContextCreator]
  - path: camel/memories/agent_memories.py
    symbols: [ChatHistoryMemory, VectorDBMemory, LongtermAgentMemory]
  - path: camel/memories/blocks/vectordb_block.py
    symbols: [VectorDBBlock, write_records]
---
## 一句话职责

CAMEL 的记忆层用三个可组合的抽象——`MemoryBlock`（只负责写与清）、`AgentMemory`（额外提供 `retrieve` 与 `get_context_creator`）、`BaseContextCreator`（把记录裁成模型上下文）——把「记什么」与「怎么喂给模型」拆开，再用短期聊天记录、长期向量记忆与两者的组合三种实现覆盖不同场景。

## 机制是什么

`camel/memories/base.py`（196 行）的 `class MemoryBlock(ABC)` 只声明两个抽象方法 `write_records` 与 `clear`，另有 `write_record`（单条包装）和 `pop_records` / `remove_records_by_indices`（默认 `raise NotImplementedError`）。它的 docstring 说明了这个设计的意图：「This class is equipped with "write" and "clear" functions. However, it intentionally does not define a retrieval interface, as the structure of the data to be retrieved may vary in different types of memory blocks.」——**故意不在这一层定义检索**，因为不同记忆块的检索语义不同（按时间窗 vs 按相似度）。

`class AgentMemory(MemoryBlock, ABC)` 在此之上加三件事：抽象属性 `agent_id`（含 setter）、抽象方法 `retrieve()` 与 `get_context_creator()`。关键是它提供了**唯一的组合入口** `get_context()`：`return self.get_context_creator().create_context(self.retrieve())`——记忆只负责“取出哪些记录”，上下文创建器只负责“怎么排、算多少 token”。另有 `clean_tool_calls()` 默认是空实现，注释写明「optional method that can be overridden by subclasses to implement cleaning of tool-related messages ... By default, it does nothing, maintaining backward compatibility.」

`camel/memories/agent_memories.py`（321 行）的三个实现：

- `ChatHistoryMemory`：包一个 `ChatHistoryBlock`，`window_size` 在构造时校验（非 int 抛 `TypeError`、负数抛 `ValueError`）；`retrieve()` 里若返回条数正好等于 `window_size`，发一条 `UserWarning` 说「较早消息不会进上下文，考虑增大 window_size」——**用警告暴露截断**。
- `VectorDBMemory`：包一个 `VectorDBBlock`，`retrieve_limit` 默认 3；`write_records` 时把最后一条 USER 记录的内容记为 `self._current_topic`，`retrieve()` 用这个 topic 做相似度查询。docstring 明确写「Notice that the most recent messages will not be added to the context.」——**向量记忆有意排除最近消息**，因为它补的是长期回忆而非当前对话。它的 `pop_records` / `remove_records_by_indices` 直接 `raise NotImplementedError("VectorDBMemory does not support removing historical records.")`。
- `LongtermAgentMemory`：同时持 `chat_history_block` 与 `vector_db_block`，`retrieve()` 返回 `chat_history[:1] + vector_db_retrieve + chat_history[1:]`——**系统消息固定在首位，向量召回插在其后、历史之前**。`write_records` 两边都写，`pop_records` 只动聊天历史（「Removes recent chat history records while leaving vector memory」）。

`camel/memories/blocks/vectordb_block.py`（111 行）的 `VectorDBBlock` 默认 `OpenAIEmbedding()` + `QdrantStorage(vector_dim=self.vector_dim)`，`vector_dim` 取自 `embedding.get_output_dim()`——**维度由嵌入模型决定并强制传给存储**，避免维度不匹配的经典故障。

## 怎么实现的

`ChatHistoryBlock.retrieve(window_size)` 的窗口逻辑很有看点：先 `record_dicts = self.storage.load()`，空则直接返回空列表（注释：「Empty memory is a valid state (e.g., during initialization)」）。当给了 `window_size`，它先算 `start_index`——若第 0 条是 `SYSTEM` 或 `DEVELOPER` 角色则为 1，否则 0；再 `preserved_messages = record_dicts[:start_index]`、`sliding_messages = record_dicts[start_index:]`、`truncated_messages = [] if window_size == 0 else sliding_messages[-window_size:]`，最后 `preserved_messages + truncated_messages`。源码用两段注释示例说明这个语义：`[system_msg] + [user_msg3, user_msg4]`。**系统消息永不被窗口挤掉**，这是它比“朴素截断”更正确的地方。

`VectorDBBlock.write_records` 先过滤空内容：`valid_records = [record for record in records if record.message.content and record.message.content.strip()]`，再为每条造 `VectorRecord(vector=self.embedding.embed(record.message.content), payload=record.to_dict(), id=str(record.uuid))` 并 `self.storage.add(v_records)`。**过滤空文本**是因为嵌入空串既无意义又会污染检索。`retrieve(keyword, limit=3)` 把 keyword 嵌入成查询向量，走 `VectorDBQuery(query_vector=..., top_k=limit)`，再把每条结果回填成 `ContextRecord(memory_record=MemoryRecord.from_dict(result.record.payload), score=result.similarity, timestamp=result.record.payload['timestamp'])`——**相似度分数被保留在 `ContextRecord.score`**，为后续按分数裁剪留了接口。

`ChatHistoryMemory.write_records` 还做一件容易漏的事：遍历记录时若 `record.agent_id == "" and self.agent_id is not None`，就把 agent_id 补上。`ChatAgent.__init__` 里也有对称逻辑（`if memory is not None: self._memory.agent_id = self.agent_id`），注释是「So we don't have to pass agent_id when we define memory」——**记忆归属在运行时补齐，而不是构造时强制传**。

## 关键取舍

**源码事实：** `camel/memories/base.py`（196 行）`MemoryBlock` docstring 原文「it intentionally does not define a retrieval interface, as the structure of the data to be retrieved may vary in different types of memory blocks」；`AgentMemory.get_context()` 为 `return self.get_context_creator().create_context(self.retrieve())`；`camel/memories/agent_memories.py`（321 行）`VectorDBMemory.pop_records` 抛 `NotImplementedError("VectorDBMemory does not support removing historical records.")`；`LongtermAgentMemory.retrieve()` 为 `chat_history[:1] + vector_db_retrieve + chat_history[1:]`；`camel/memories/blocks/vectordb_block.py`（111 行）`write_records` 先过滤 `record.message.content.strip()`。

**架构推论：** 「写接口与检索接口分层」让同一存储能组合出不同检索语义，**比“一个 memory 类包打天下”更可扩展**。

**架构推论：** 「系统消息固定在前 + 窗口只截中间」是**把“身份”与“近期对话”分开保留**，避免角色设定被窗口挤掉。

**架构推论：** 「长期记忆不支持回滚」是刻意取舍——向量库没有可靠的时间序删除语义，**与其给不可靠的 `pop_records`，不如显式抛错**。

**架构推论：** 「空内容不写入向量库」是数据质量的前置过滤，**代价是空消息在长期记忆里永久缺失**。

而有一处主核明显更强：**「存储层的能力边界由能力声明而非异常表达」**。CAMEL 的 `pop_records` / `remove_records_by_indices` 只有运行到才抛 `NotImplementedError`；对照 `engine/db/src/spi/` 的 `index_am.h` / `storage_am.h`——**主核把每个访问方法支持哪些能力做成显式的 AM 结构体字段，注册期就能判断**。agent 的记忆后端若也能在接入时声明能力矩阵，编排层就能提前选择路线，而不是运行到一半才发现“这个记忆删不掉”。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `camel/memories/base.py` | `MemoryBlock` | 只定义写/清，故意不定义检索 |
| `camel/memories/base.py` | `AgentMemory` | 加 `retrieve` / `get_context_creator` / `get_context` |
| `camel/memories/base.py` | `BaseContextCreator` | 上下文创建抽象 |
| `camel/memories/agent_memories.py` | `ChatHistoryMemory` | 短期窗口记忆（保留系统消息） |
| `camel/memories/agent_memories.py` | `VectorDBMemory` | 长期向量记忆（按 topic 召回） |
| `camel/memories/agent_memories.py` | `LongtermAgentMemory` | 两块的组合 |
| `camel/memories/blocks/vectordb_block.py` | `VectorDBBlock` / `write_records` | 写入向量库并过滤空内容 |

## 参考

- [CAMEL 源码：memories/agent_memories.py](https://github.com/camel-ai/camel/blob/master/camel/memories/agent_memories.py)
- [Qdrant 向量检索文档](https://qdrant.tech/documentation/)
- [MemGPT 论文（arXiv:2310.08560）](https://arxiv.org/abs/2310.08560)

## 与主核 / AI 的关系

记忆层解决的是「哪些历史该进上下文」，主核 `engine/db/` 解决的是「哪些版本该对当前事务可见」——**两者都是“按可见性规则筛选历史”**。

**对照一：`ChatHistoryBlock` 的窗口与 `mvcc_visible` 的快照。** `window_size` 截断把旧消息排除出上下文，对应 `camel` 之外的主核 `engine/db/src/txn/mvcc.c` 里 `mvcc_visible`（读路径用，每行都要调）——它决定哪些版本对当前快照可见，且注释强调「常见的“老数据”（xmin 已提交、xmax=0）走最快路径」。**区别：MVCC 有精确的可见性判据与 `xmin`/`xmax` 头，CAMEL 的窗口只有“保留最近 N 条”**。**启示：上下文裁剪也应有可判定的规则与可审计的边界**。

**对照二：`LongtermAgentMemory` 的拼接顺序与行序语义。** `chat_history[:1] + vector_db_retrieve + chat_history[1:]` 明确把系统消息前置、向量召回夹在中间；这类似 PG 执行器里 `sort` 必须按 `timestamp` 保证顺序（`ScoreBasedContextCreator.create_context` 确实 `remaining_records.sort(key=lambda record: record.timestamp)`）。**启示：上下文拼接顺序一旦有语义，就必须在代码里显式固定并加测试**。

**对照三：`VectorDBBlock` 的维度约束与 HNSW 的维度一致性。** `vector_dim = self.embedding.get_output_dim()` 再传给 `QdrantStorage(vector_dim=...)`，等价于 `engine/db/src/modalities/vector/hnsw.c` 对维度与距离度量的硬要求（该文件注释写「这里的每一处都按论文 / hnswlib 的原文来，没有“我觉得这样更好”的改动」）。**启示：嵌入维度与索引维度必须由同一个来源驱动**，否则会静默失效。

**对照四：`write_records` 过滤空内容与 VACUUM 的死元组清理。** 空文本不入库是写入侧过滤；`engine/db/src/txn/vacuum.c` 是清理侧回收——两者都在"让存储里只有有价值的数据"。**启示：写入侧的前置过滤与清理侧的后置回收应当配对存在**，否则垃圾要么污染检索、要么永留。

**对照五：`pop_records` 抛 `NotImplementedError` 与 `pg_locks` / 能力声明。** CAMEL 的长期记忆无法删除，只能靠抛出表达；主核用 `storage_am.h` / `index_am.h` 的能力字段与 `pg_locks` 视图把“能做/不能做/正在做”显式化。**启示：agent 记忆后端应当在接入时声明能力矩阵**，让编排层在接入期就知道“这个后端删不删得掉记录”，而不是等到运行期抛异常。

对 agent 工程最直接的价值有五条。其一，**写接口与检索接口分开**，同一存储可换多种召回策略。其二，**系统消息永不被窗口挤掉**，身份设定与会话内容分账。其三，**长期记忆明确排除最近消息**，避免与短期记忆重复。其四，**相似度分数随记录返回**，为后续“按分裁剪”留口子。其五，**「可见性规则可判定、能力矩阵可声明、拼接顺序显式固定」**——这三条是主核领先、agent 记忆系统最该补的课。
