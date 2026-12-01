---
project: graphiti
feature: extraction
title: 实体与关系抽取
page_type: feature
schema_version: 1
refs:
  - path: graphiti_core/utils/maintenance/node_operations.py
    symbols: [extract_nodes, _build_entity_types_context, _create_entity_nodes, _collapse_exact_duplicate_extracted_nodes]
  - path: graphiti_core/prompts/extract_nodes.py
    symbols: [extract_message, extract_text, classify_nodes]
  - path: graphiti_core/prompts/extract_edges.py
    symbols: [edge, EdgeTimestamps]
  - path: graphiti_core/utils/maintenance/edge_operations.py
    symbols: [extract_edges, enforce_edge_type_signatures, build_episodic_edges]
---
## 一句话职责

用 LLM 从 episode 文本抽取实体节点、事实三元组与属性，并按用户自定义的 Pydantic 类型/签名做校验与强制，产出可直接进入去重解析阶段的 `EntityNode` / `EntityEdge`。

## 机制是什么

**Graphiti 的抽取层不是「一个 prompt 吃天下」，而是按 episode 来源分派不同提示词。** `_call_extraction_llm` 里：`EpisodeType.message` → `extract_nodes.extract_message`，`EpisodeType.text` → `extract_nodes.extract_text`，`EpisodeType.json` → `extract_nodes.extract_json`，其他回退到 text；每次调用都带 `response_model=ExtractedEntities` 与 `group_id=episode.group_id`（后者影响多语言指令）。

**实体提示词的核心纪律是「只抽具体、可唯一识别的实体」。** `extract_message` 的 system prompt 是「You are an entity extraction specialist for conversational messages. NEVER extract abstract concepts, feelings, or generic words」，user prompt 用长清单禁止代词、抽象情感、泛化名词（day/people/work/stuff）、无唯一性的媒体/事件名词、泛指机构词、句子片段、形容词短语，以及「bare relational or kinship terms」——要求把「dad」写成「Nisha's dad」，把「dog」写成「Jordan's dog」。还有一条 speaker 规则：对话行冒号前的说话人必须作为第一个实体，且同一说话人只抽一次。

**自定义类型是这一层的第二个独有面。** `extract_nodes` 先 `_build_entity_types_context` 给每个类型分配 `entity_type_id`（从 0 的 `Entity` 起），把 docstring 作为描述交给模型；`excluded_entity_types` 过滤掉不想进图的类型——docstring 说「Can include 'Entity' to exclude the default entity type」。若过滤后为空，`extract_nodes` 直接返回 `([], {})`，连 LLM 都不调。

**关系抽取有类型签名强制。** `extract_edges` 构造 `edge_types_context` 时给每个自定义边类型附上 `fact_type_signatures`（来自 `edge_type_map` 的 `(source, target)` 对）与 `fact_type_description = type_model.__doc__`。`strict_edge_types=False` 时提示词允许「derive a `relation_type` ... in SCREAMING_SNAKE_CASE (e.g., WORKS_AT)」；`strict_edge_types=True` 时只允许已声明类型且必须匹配签名，否则「skip it. Do not derive a new relation_type」。

## 怎么实现的

**`extract_nodes` 的上下文构造**（`node_operations.py`，1373 行）：`entity_types_context = _filter_entity_types_context(_build_entity_types_context(entity_types), excluded_entity_types)`；多 episode 时往 `custom_extraction_instructions` 追加第 7 条「Episode Attribution」，说明内容里含 `[Episode 0] / [Episode 1]` 标记且每个头带时间戳，实体要填 `episode_indices`。调用 `_extract_nodes_single` 后用 `[e for e in extracted_entities if e.name.strip()]` 过滤空名，再 `_create_entity_nodes` 转成 `EntityNode`，最后 `_collapse_exact_duplicate_extracted_nodes` 合并同消息内规范化名称相同的节点。

**同消息去重的策略很具体**：`_collapse_exact_duplicate_extracted_nodes` 只合并 `_normalize_string_exact`（小写 + 折叠空白）后相同的节点；当两者 specificity 不同时保留更具体的——「keep the more specific node (for example, `Person` over bare `Entity`)」；比较规则是先比除去 `Entity` 的标签数，再比名字长度。被丢弃节点的 episode 索引通过 `node_episode_index_map` 合并进 canonical 节点，保证归属不丢。

**`extract_edges` 的上下文**（`edge_operations.py`，1237 行）：`latest_episode = max(episodes, key=lambda ep: ep.valid_at)` 作为主参考时间；多 episode 时追加第 8 条 Episode Attribution，要求每条事实填 `episode_indices`。调 `generate_prompt_response(..., 'extract_edges.edge', ..., response_model=ExtractedEdges, max_tokens=16384)` 后，逐条校验 source/target 名非空、fact 非空，跳过空值并 warning。

**签名强制发生在 `resolve_extracted_edges` 里**：`_edge_types_for_endpoints` 用节点 labels + `['Entity']` 与 `edge_type_map` 做笛卡尔积，找出每条边可用的自定义类型；`enforce_edge_type_signatures` 的 docstring 说明：若边名是已声明签名类型但不在匹配集合里，`strict_edge_types` 时 drop 并 log「Dropping edge %s: name %s does not match the endpoint signature」，否则改名 `DEFAULT_EDGE_NAME` 并清空 attributes。没有声明签名的类型对所有实体对适用，直接放行。

**`extract_edges` 的返回是三元组**：`(extracted_edges, materialized_nodes)`——docstring 说第二个返回值是「any endpoint nodes materialized onto `nodes` for dangling source/target names that survived edge filters」，即边引用了未在实体抽取里出现的端点时，会补建节点。

**属性抽取是独立步骤**：`extract_attributes_from_nodes` 在边解析之后执行，并只把 `new_edges` 传给摘要生成——注释「to avoid duplicating facts that already exist in the graph」。

## 关键取舍

**源码事实：** `graphiti_core/prompts/extract_nodes.py`（711 行）`extract_message` 的 system prompt 原文「NEVER extract abstract concepts, feelings, or generic words」，user prompt 禁止 bare kinship terms 并要求「extract 'Nisha's dad' not 'dad'」。`graphiti_core/utils/maintenance/node_operations.py`（1373 行）`_call_extraction_llm` 按 `EpisodeType.message/text/json` 分派三个 prompt；`_collapse_exact_duplicate_extracted_nodes` 的 docstring「keep the more specific node (for example, `Person` over bare `Entity`)」。`graphiti_core/utils/maintenance/edge_operations.py`（1237 行）`extract_edges` 的 `max_tokens=16384`、`latest_episode = max(episodes, key=lambda ep: ep.valid_at)`；`enforce_edge_type_signatures` 在 strict 模式「dropped」，非 strict 改名 `DEFAULT_EDGE_NAME` 并清空 attributes。`graphiti_core/prompts/extract_edges.py`（369 行）的 `edge` prompt 对 strict 模式写「skip it. Do not derive a new relation_type」。

**架构推论：** 「提示词即约束层」——用长禁令清单把抽取质量前移到模型调用，而不是事后清洗。

**架构推论：** 「按 episode 来源分派 prompt」让 message 的 speaker 规则不污染 text/json 抽取，代价是提示词维护面变宽。

**架构推论：** 「同消息合并只按规范化名称」刻意做窄，避免把两个同名不同实体错误合并；真正去重留给下一阶段的多路候选。

**架构推论：** 「strict 类型直接丢边」把自定义 schema 当契约而非建议，适合生产；非 strict 改名是兼容旧数据的降级路径。

**而有一处主核明显更强：输入校验的确定性。** PG 的 `CHECK` 约束与列类型在写入前就能拒绝非法值；Graphiti 的签名校验依赖 prompt 遵守 + 两处 Python 后处理，模型仍可能返回不在 `entities` 列表里的端点（只能靠 materialize 补节点）。

对 agent 工程最直接的价值有五条。其一，**抽取提示词要分来源，别混用**。其二，**用长禁令清单压制泛化实体**。其三，**自定义 schema 要同时进入 prompt 与后处理校验**。其四，**同批去重只做保守合并**。其五，**多 episode 要显式标注归属索引**。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `graphiti_core/utils/maintenance/node_operations.py` | `extract_nodes` | 实体抽取总入口 |
| `graphiti_core/utils/maintenance/node_operations.py` | `_build_entity_types_context` | 类型上下文构造 |
| `graphiti_core/utils/maintenance/node_operations.py` | `_create_entity_nodes` | 抽取结果转节点 |
| `graphiti_core/utils/maintenance/node_operations.py` | `_collapse_exact_duplicate_extracted_nodes` | 同消息合并 |
| `graphiti_core/prompts/extract_nodes.py` | `extract_message` | 消息抽取提示词 |
| `graphiti_core/prompts/extract_nodes.py` | `extract_text` / `classify_nodes` | 文本抽取与分类 |
| `graphiti_core/prompts/extract_edges.py` | `edge` | 事实三元组提示词 |
| `graphiti_core/prompts/extract_edges.py` | `EdgeTimestamps` | 时间戳响应模型 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `extract_edges` | 边抽取入口 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `enforce_edge_type_signatures` | 类型签名强制 |
| `graphiti_core/utils/maintenance/edge_operations.py` | `build_episodic_edges` | episode-entity 边构造 |

## 参考

- [Graphiti 源码仓库](https://github.com/getzep/graphiti)
- [Graphiti 源码：graphiti_core/utils/maintenance/node_operations.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/utils/maintenance/node_operations.py)
- [Graphiti 源码：graphiti_core/prompts/extract_nodes.py](https://github.com/getzep/graphiti/blob/main/graphiti_core/prompts/extract_nodes.py)
- [Pydantic 结构化输出文档](https://docs.pydantic.dev/latest/concepts/json_schema/)

## 与主核 / AI 的关系

Graphiti 的抽取层把「数据清洗」放进 LLM 提示词与 Python 后处理，主核则把输入校验放进 catalog 与 COPY 路径；两者都在「进入存储前」划一道关，但确定性差别很大。

**`extract_message` 的禁令清单对应主核的 `CHECK` 约束与列类型。** PG 在 `COPY` 导入时就能拒绝类型不符的行，Graphiti 只能靠提示词说「NEVER extract abstract concepts」——**主核的约束是引擎强制，Graphiti 的约束是概率性的**。

**`_build_entity_types_context` 的 `entity_type_id` 对应主核 catalog 的 type OID。** 两者都是「类型的机器可读标识 + 人类可读描述」；PG 的 `pg_type` 可由 `EXPLAIN` 与 `pg_attribute` 反查，Graphiti 的类型上下文只在 prompt 里出现一次，没有系统表可查询。

**`enforce_edge_type_signatures` 对应主核的外键与域约束。** 签名不匹配时 drop 或改名，类似 PG 拒绝非法外键；但 PG 的拒绝发生在事务内、可回滚，Graphiti 的 drop 是应用层决策，无法用事务撤销。

**`extract_attributes` 的 preamble（在 `LLMClient` 里）对应主核的 `NOT NULL` 与默认值。** 它告诉模型「Field descriptions describe what a real value LOOKS LIKE — they are NEVER themselves valid values」，这是 LLM 特有的失败模式，主核的 `NOT NULL` 不涉及语义误读。

**`episode_indices` 归属对应主核的 WAL 记录来源。** 都是「这条数据从哪来」的元信息，但 WAL 有 LSN 与检查点保证顺序，`episode_indices` 只是模型自报的列表，没有独立校验。

**有一处主核明显更强：约束的可枚举与可查询。** PG 的 `pg_constraint` / `pg_type` / `information_schema` 能回答「当前有哪些约束、谁定义的」；Graphiti 的类型签名散落在 Python dict 与 prompt 文本里，没有系统视图。

对 agent 工程最直接的价值有五条。其一，**抽取提示词要按输入来源分派**。其二，**用显式禁令清单约束模型输出粒度**。其三，**自定义类型要同时给 id、描述与后处理校验**。其四，**保守合并同批重复，激进去重留给独立阶段**。其五，**多来源输入必须保留归属索引**。
