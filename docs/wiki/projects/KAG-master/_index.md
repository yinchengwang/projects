---
project: kag_master
page_type: overview
display_name: kag_master
repo: https://github.com/OpenSPG/KAG
license: Apache-2.0
language: Python
stars: 9201
stars_as_of: 2026-11-29
refs:
  - path: kag/builder/default_chain.py
    symbols: [DefaultStructuredBuilderChain]
  - path: kag/builder/runner.py
    symbols: [BuilderChainRunner]
  - path: kag/builder/component/splitter/outline_splitter.py
    symbols: [OutlineSplitter]
  - path: kag/builder/component/extractor/schema_free_extractor.py
    symbols: [SchemaFreeExtractor]
---

# kag_master

## 一句话职责

kag_master 的机制参考页：覆盖它在 7 个机制分组里的 36 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（36 篇 / 7 组）

### A 构图链与运行调度

- [三条构图链的组装](a01-topic01.md)
- [BuilderChainRunner 的并行推进与检查点](a02-builder-chain-runner.md)
- [BuilderChainStreamRunner 的进程池与跨进程重建链](a03-builder-chain-stream-runner.md)
- [扫描器与数据源抽象](a04-topic04.md)
- [Registrable 的注册表与配置展开](a05-registrable.md)

### B 文档切分与轮廓

- [OutlineSplitter 的轮廓树构建](a06-outline-splitter.md)
- [outline 对齐的分批重叠与规则回退](a07-outline.md)
- [outline 切块与原文跨度重放](a08-outline-2.md)
- [多格式 Reader 与 chunk 数据模型](a09-reader-chunk.md)

### C 知识抽取与对齐

- [SchemaFreeExtractor 的 NER→标准化→三元组](a10-schema-free-extractor-n-e-r.md)
- [SchemaConstraintExtractor 的 schema 约束抽取](a11-schema-constraint-extractor-schema.md)
- [KnowledgeUnitSchemaFreeExtractor 的知识单元装配](a12-knowledge-unit-schema-free-extractor.md)
- [SPGAligner 的属性合并与图转换](a13-s-p-g-aligner.md)
- [原子查询抽取与 sourceChunk 边](a14-source-chunk.md)
- [表格抽取与上下文提示](a15-topic15.md)

### D 向量化、写入与检查点

- [EmbeddingVectorManager 的占位符批](a16-embedding-vector-manager.md)
- [KGWriter 的命名空间与属性标准化](a17-k-g-writer.md)
- [写入检查点与幂等](a18-topic18.md)
- [检查点后端与位点管理](a19-topic19.md)

### E 逻辑形式与检索工具

- [GetSPONode 与逻辑形式解析](a20-get-s-p-o-node.md)
- [EntityLinking 的多路召回与类型重排](a21-entity-linking.md)
- [PprChunkRetriever 的图传播与文本兜底](a22-ppr-chunk-retriever.md)
- [RCRetrieverOnOpenSPG 的薄封装](a23-r-c-retriever-on-open-s-p-g.md)
- [KAGRetrieverOutputMerger 的 RRF 与归一化](a24-k-a-g-retriever-output-merger-r-r-f.md)
- [图 API 与搜索 API 的抽象层](a25-a-p-i-a-p-i.md)

### F 查询编排与服务

- [KAGFlow 的 DAG 构建与逐层执行](a26-k-a-g-flow-d-a-g.md)
- [KagMerger 的加权归一化与摘要](b01-kag-merger.md)
- [KAGHybridRetrievalExecutor 的优先级分组](b02-k-a-g-hybrid-retrieval-executor.md)
- [KAGStaticPlanner 的改写与终结判定](b03-k-a-g-static-planner.md)
- [do_qa_pipeline 的知识库与检索器装配](b04-do-qa-pipeline.md)
- [报告器与结构化统计](b05-topic31.md)
- [MCP 工具服务器与异步任务](b06-m-c-p.md)

### G 图存储与索引族

- [MemoryGraph 的单例与检查点加载](b07-memory-graph.md)
- [索引族与检索器配置生成](b08-topic34.md)
- [子图与检索结果的数据模型](b09-topic35.md)
- [服务配置与占位符解析](b10-topic36.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/OpenSPG/KAG`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [kag_master 源码仓库](https://github.com/OpenSPG/KAG)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。kag_master 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
