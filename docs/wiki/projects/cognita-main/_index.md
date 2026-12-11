---
project: cognita_main
page_type: overview
display_name: cognita_main
repo: https://github.com/truefoundry/cognita
license: Apache-2.0
language: Python
stars: 4406
stars_as_of: 2026-11-23
refs:
  - path: backend/settings.py
    symbols: [Settings]
  - path: backend/constants.py
    symbols: [DataSourceType]
  - path: backend/types.py
    symbols: [ConfiguredBaseModel]
  - path: backend/utils.py
    symbols: [AsyncProcessPoolExecutor]
---

# cognita_main

## 一句话职责

cognita_main 的机制参考页：覆盖它在 6 个机制分组里的 29 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（29 篇 / 6 组）

### A 配置与模型网关

- [Settings 的环境校验与派生配置](a01-settings.md)
- [模型网关的四类模型注册与缓存](a02-topic02.md)
- [模型实例的键设计与参数隔离](a03-topic03.md)
- [reranker 的 Infinity 请求与相关性落回](a04-reranker-infinity.md)

### B 数据源与加载

- [DataSource FQN 与三类命名空间](a05-data-source-f-q-n.md)
- [加载器注册表与 TrueFoundry 条件注册](a06-true-foundry.md)
- [加载器的快照过滤与批次产出](a07-topic07.md)
- [Web 加载器的 sitemap 与变更探测](a08-web-sitemap.md)
- [批次迭代器与临时目录边界](a09-topic09.md)

### C 解析与切块

- [解析器注册表与扩展名优先级](a10-topic10.md)
- [UnstructuredIoParser 的远程切块与重试](a11-unstructured-io-parser.md)
- [多模态解析器的 PDF 到 VLM 流水线](a12-p-d-f-v-l-m.md)
- [音频解析的流式转写与二次切块](a13-topic13.md)
- [视频解析器的音画双路汇总](a14-topic14.md)

### D 索引作业与元数据

- [ingestion run 状态机与失败出口](a15-ingestion-run.md)
- [全量与增量：旧向量快照的获取与清理](a16-topic16.md)
- [批次切块与 chunk 元数据注入](a17-chunk.md)
- [Prisma 元数据存储的关联与事务](a18-prisma.md)
- [本地进程池与远程作业双路径](a19-topic19.md)

### E 向量库适配

- [BaseVectorDB 契约与 provider 工厂](a20-base-vector-d-b-provider.md)
- [Qdrant 集合创建与 payload 索引](a21-qdrant-payload.md)
- [Qdrant 增量 upsert 的先加后删](a22-qdrant-upsert.md)
- [Qdrant 集合迁移与自定义分片拒绝](a23-qdrant.md)

### F 查询检索与服务端

- [查询控制器装饰器与动态路由](a24-topic24.md)
- [retriever 配置的 pydantic 校验分支](a25-retriever-pydantic.md)
- [四种检索器的装配与嵌套](a26-topic26.md)
- [LCEL 链与流式 SSE 输出](b01-l-c-e-l-s-s-e.md)
- [多模态问答的生成路径](b02-topic28.md)
- [进程池健康检查与自动重启](b03-topic29.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/truefoundry/cognita`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [cognita_main 源码仓库](https://github.com/truefoundry/cognita)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。cognita_main 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
