---
project: quivr_main
page_type: overview
display_name: quivr_main
repo: https://github.com/QuivrHQ/quivr
license: MIT
language: Go
stars: 39654
stars_as_of: 2026-11-23
refs:
  - path: internal/content/content.go
    symbols: [CheckRawInput]
  - path: internal/content/searchable.go
    symbols: [AnchorText]
  - path: internal/retrieval/plugin.go
    symbols: [Profiles]
  - path: internal/retrieval/retrieval.go
    symbols: [validModalities]
---

# quivr_main

## 一句话职责

quivr_main 的机制参考页：覆盖它在 8 个机制分组里的 71 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（71 篇 / 8 组）

### A 内容模型与不可变发布

- [Corpus、Record 与 Version 的三层身份](a01-corpus-record.md)
- [Receipt 的幂等接受与 Withdraw 围栏](a02-receipt-withdraw.md)
- [Version 不可变发布与 Publication 原子事务](a03-version-publication.md)
- [Manifest 的结构校验与 Blob 来源验证](a04-manifest-blob.md)
- [Companion Blob 与 Upload Session 的可信边界](a05-companion-blob.md)
- [Lookup 批量水化与 BlobCache 并发](a06-lookup-blob-cache.md)

### B 插件协议与流水线计划

- [插件 manifest 校验与 Issue 定位](a07-manifest-issue.md)
- [Pin 的静态装载与端点熔断](a08-pin.md)
- [Pipeline Plan 的解析与角色分配](a09-pipeline-plan.md)
- [插件注册生命周期与版本回滚](a10-topic10.md)
- [插件贡献的类型与能力协商](a11-topic11.md)
- [在线 apply 的声明式对账与重放日志](a12-apply.md)

### C 归一化、切分与检索管线

- [路由 Blob 的归一化状态机与隔离回退](a13-blob.md)
- [切分嵌入的插件派生与 Embedding Artifact 复用](a14-embedding-artifact.md)
- [渐进富化的两阶段与超时围栏](a15-topic15.md)
- [Lexical 分析与字段索引](a16-lexical.md)
- [四轮检索协议的候选服务与重排守卫](a17-topic17.md)
- [检索 profile 的预算、降级与搜索链记账](a18-profile.md)
- [查询向量的共享 LRU 与故障去重](a19-l-r-u.md)
- [跨语料混合检索与路由级排序融合](a20-topic20.md)
- [多模态查询与区域标签过滤](a21-topic21.md)

### D 投影、向量空间与重建

- [向量空间注册、served/evaluation 与 promotion](a22-served-evaluation.md)
- [命名向量哈希与物理 collection 私有化](a23-collection.md)
- [投影发布、seeded 对象与批量合并](a24-seeded.md)
- [投影代际路由与重建原子切流](a25-topic25.md)
- [回填的游标、覆盖与暂停围栏](a26-topic26.md)
- [工作队列双通道与租约](b01-topic27.md)
- [Weaviate passage 选择与段内 BM25](b02-weaviate-passage.md)
- [跨模态质心校正](b03-topic29.md)
- [可见性过滤器编译与 ACL 覆盖](b04-a-c-l.md)
- [facets、元数据与统计的单一快照](b05-facets.md)

### E 调度、运维与可观测

- [Temporal intent 分道、租约与重复启动](b06-temporal-intent.md)
- [隔离筛选、reprocess 估算与重跑围栏](b07-reprocess.md)
- [purge、tombstone 与 legal hold](b08-purge-tombstone.md)
- [Saved Query 与 Subscription 的不可变版本](b09-saved-query.md)
- [订阅评估的 FanOut、幂等 Match 与 Delivery](b10-fan-out-match.md)
- [变更日志、游标过期与并行起点](b11-topic37.md)
- [审计事件与敏感命令的事务内记录](b12-topic38.md)
- [可见性 principals 与最小权限](b13-principals.md)
- [在线命令、MCP 与退出码协议](b14-m-c-p.md)
- [本地栈、契约测试与发布门禁](b15-topic41.md)

### F HTTP 契约与数据治理

- [HTTP v0 契约与 generated transport](b16-h-t-t-p-generated.md)
- [API key 权限、Corpus scope 与动作表](b17-a-p-i-key.md)
- [Corpus 生命周期、归档与统计](b18-corpus.md)
- [操作控制面：重建/回填/取消/暂停](b19-topic45.md)
- [对象存储与 Blob 去重边界](b20-blob-2.md)
- [文档与演示应用的边界](b21-topic47.md)

### G 采集连接器与来源治理

- [连接器实例的来源命名空间绑定](b22-topic48.md)
- [采集 checkpoint 与幂等收敛](b23-checkpoint.md)
- [采集页数、附件预算与软时限](b24-topic50.md)
- [连接器凭据的只写存放与轮换](b25-topic51.md)
- [连接器健康：沉默与拒绝访问的分野](b26-topic52.md)
- [连接器用量按 UTC 日计数](c01-u-t-c.md)
- [连接器签名重放防护](c02-topic54.md)
- [push webhook 路由与签名回调](c03-push-webhook.md)
- [连接器暂停、恢复与 run 请求](c04-run.md)
- [来源路由与推送保护围栏](c05-topic57.md)
- [附件上传授权与 Blob 承诺](c06-blob-3.md)
- [采集页提交并发与进度回报](c07-topic59.md)

### H 信号与持续检索

- [事件聚类与语言条件阈值](c08-topic60.md)
- [5-gram 包含度与引语排除](c09-gram.md)
- [关系分类：转发、改写与独立佐证](c10-topic62.md)
- [句向量方向覆盖与改写判定](c11-topic63.md)
- [槽位差异：数字与日期的区间对齐](c12-topic64.md)
- [来源归因抽取](c13-topic65.md)
- [结构性新闻噪声分类](c14-topic66.md)
- [可选 framing 与 SignalReport 信封](c15-framing-signal-report.md)
- [Saved Query 向量与查询归一化](c16-saved-query-2.md)
- [订阅预览与匹配证据边界](c17-topic69.md)
- [评估器迁移与退休](c18-topic70.md)
- [MCP catalogue 与读/ingest 双 profile](c19-m-c-p-catalogue.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/QuivrHQ/quivr`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [quivr_main 源码仓库](https://github.com/QuivrHQ/quivr)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。quivr_main 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
