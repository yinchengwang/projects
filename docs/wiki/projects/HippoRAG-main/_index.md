---
project: hipporag_main
page_type: overview
display_name: hipporag_main
repo: https://github.com/OSU-NLP-Group/HippoRAG
license: MIT
language: Python
stars: 4145
stars_as_of: 2026-11-29
refs:
  - path: src/hipporag/HippoRAG.py
    symbols: [HippoRAG]
  - path: src/hipporag/StandardRAG.py
    symbols: [StandardRAG]
  - path: src/hipporag/embedding_store.py
    symbols: [BaseEmbeddingStore]
  - path: src/hipporag/rerank.py
    symbols: [Fact]
---

# hipporag_main

## 一句话职责

hipporag_main 的机制参考页：覆盖它在 6 个机制分组里的 29 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（29 篇 / 6 组）

### A 配置、装配与组件生命周期

- [BaseConfig 单一配置与启动期校验](a01-base-config.md)
- [组件注入与 index_identity 责任绑定](a02-index-identity.md)
- [LLM 后端路由与 SQLite 响应缓存](a03-l-l-m-s-q-lite.md)
- [嵌入模型 provider 路由与指令模式](a04-provider.md)

### B 语料预处理与 OpenIE 知识抽取

- [文本预处理与 Chunk 溯源](a05-chunk.md)
- [在线 OpenIE 两阶段并发抽取](a06-open-i-e.md)
- [离线 OpenIE 的批量推理路径](a07-open-i-e-2.md)
- [损坏 JSON 修复与三元组过滤](a08-j-s-o-n.md)
- [OpenIE 状态持久化与 producer provenance](a09-open-i-e-producer.md)

### C 三类嵌入库与图的构建

- [三类嵌入库与 MD5 hash ID](a10-m-d5-hash.md)
- [事实边：来源计数与有向化](a11-topic11.md)
- [段落边与实体到段落反查](a12-topic12.md)
- [同义边增量 KNN 构建](a13-k-n-n.md)
- [边元数据合并与重复边清理](a14-topic14.md)

### D 索引状态一致性与删除

- [图 pickle 原子写与 schema 标记](a15-pickle-schema.md)
- [index_manifest 配置指纹绑定](a16-index-manifest.md)
- [force_* 标志与旧状态拒绝](a17-force.md)
- [delete 的多结构联动清理](a18-delete.md)
- [prepare_retrieval_objects 对齐校验](a19-prepare-retrieval-objects.md)

### E 检索、重排与迭代推理

- [双指令查询编码与复用](a20-topic20.md)
- [事实打分与 min-max 归一化](a21-min-max.md)
- [DSPyFilter 事实重排](a22-d-s-py-filter.md)
- [PPR 图检索与种子加权](a23-p-p-r.md)
- [DPR 回退与结果构建](a24-d-p-r.md)
- [IRCoT 迭代检索与分数合并](a25-i-r-co-t.md)

### F 服务化、评测与对照基线

- [QA 生成与答案抽取](a26-topic26.md)
- [检索/QA 评测指标](b01-topic27.md)
- [MCP 工具服务与只读模式](b02-m-c-p.md)
- [StandardRAG 对照基线](b03-standard-r-a-g.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/OSU-NLP-Group/HippoRAG`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [hipporag_main 源码仓库](https://github.com/OSU-NLP-Group/HippoRAG)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。hipporag_main 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
