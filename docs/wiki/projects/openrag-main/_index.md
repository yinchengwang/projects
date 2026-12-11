---
project: openrag_main
page_type: overview
display_name: openrag_main
repo: https://github.com/langflow-ai/openrag
license: Apache-2.0
language: Python
stars: 4699
stars_as_of: 2026-11-29
refs:
  - path: src/services/search_service.py
    symbols: [SearchService]
  - path: src/services/search_cache.py
    symbols: [SingleflightTTLCache]
  - path: src/services/search_suggest.py
    symbols: [normalize_suggest_query]
  - path: src/services/llm_gateway.py
    symbols: [LlmGatewayError]
---

# openrag_main

## 一句话职责

openrag_main 的机制参考页：覆盖它在 8 个机制分组里的 65 处关键实现，每一页讲清一个读者会卡住的点。

## 机制是什么

本项目按「用户能做什么 → 坏了会怎样 → 跨哪几个文件」三条判据切分机制，而不是按源码模块或函数名切分。因此同一目录下的两页不会讲同一件事，相邻页之间也不靠目录结构暗示关系——每页自己交代上下游。

## 怎么实现的

每页按十节展开：先讲场景，再给一句话职责，然后拆机制、数据结构、实现路径与一次操作里的状态变化，最后落到关键取舍、常见误解与源码位置。配图只画文字与表格说不清的卡点，不为凑数画图。

## 机制导航（65 篇 / 8 组）

### A 混合检索与排序

- [过滤子句到 OpenSearch DSL 的翻译](a01-open-search-d-s-l.md)
- [embedding 空间发现与逐模型向量](a02-embedding.md)
- [多模型 KNN 与 dis_max 混合排序](a03-k-n-n-dis-max.md)
- [inner kNN 过滤与 exact fallback](a04-inner-k-n-n.md)
- [num_candidates 不支持时的降级重发](a05-num-candidates.md)
- [token 查询的文件级收窄](a06-token.md)
- [分数阈值与 function_score 的 DLS 陷阱](a07-function-score-d-l-s.md)
- [facet 聚合与站点元数据排除](a08-facet.md)

### B 缓存、建议与降级信号

- [Singleflight 缓存与 generation 失效](a09-singleflight-generation.md)
- [查询向量缓存与文本归一化](a10-topic10.md)
- [建议候选从高排名 chunk 文本提取](a11-chunk.md)
- [预览片段的 keyword 与 semantic 取舍](a12-keyword-semantic.md)
- [用户维度缓存失效与建议计数](a13-topic13.md)
- [磁盘空间错误与降级告警信号](a14-topic14.md)

### C 向量字段与索引写入

- [每个模型一个 chunk_embedding 字段](a15-chunk-embedding.md)
- [JVector 与 disk_ann 的 mapping 单一来源](a16-j-vector-disk-ann.md)
- [动态 mapping 的并发竞态处理](a17-mapping.md)
- [写入作用域与 chunk_id 防串](a18-chunk-id.md)
- [bulk 部分失败与选择性重试](a19-bulk.md)
- [ingest_run 的部分写入清理](a20-ingest-run.md)
- [写入后缓存失效](a21-topic21.md)

### D 摄取任务与失败分类

- [UploadTask 与 FileTask 的状态机](a22-upload-task-file-task.md)
- [全局 worker semaphore 与文件取消](a23-worker-semaphore.md)
- [不可重试文件错误的子串判定](a24-topic24.md)
- [OpenSearch 传输错误的分类元数据](a25-open-search.md)
- [凭据失效与上下文窗口错误](a26-topic26.md)
- [指数退避与摄取超时](b01-topic27.md)
- [定期清理旧任务](b02-topic28.md)

### E Docling 两阶段与文件名竞态

- [两阶段轮询把 Langflow 槽位让出](b03-langflow.md)
- [SUCCESS 后仍需取到结果 payload](b04-s-u-c-c-e-s-s-payload.md)
- [退避、NOT_FOUND 容忍与超时预算](b05-n-o-t--f-o-u-n-d.md)
- [OCR 语言码按引擎翻译](b06-o-c-r.md)
- [加密 PDF 与 payload 超限的识别](b07-p-d-f-payload.md)
- [filename_claims 的在途文件名占用](b08-filename-claims.md)
- [claim 被拒后的 holder 失败回退](b09-claim-holder.md)
- [重复文件替换与 ACL 归属边界](b10-a-c-l.md)
- [连接器来源 chunk 的删除边界](b11-chunk-2.md)

### F agent、对话与会话所有权

- [Pydantic AI 驱动的原生 agent 循环](b12-pydantic-agent.md)
- [agent 工具集：搜索、原样 DSL、计算与 URL](b13-agent-d-s-l.md)
- [calculator 的 AST 与资源上限](b14-calculator-a-s-t.md)
- [URL 读取的 DNS 重绑定防护](b15-u-r-l-d-n-s.md)
- [不可信文本围栏与流式事件](b16-topic42.md)
- [nudges 的原生与 Langflow 双路](b17-nudges-langflow.md)
- [历史 prompt 的裁剪与工具结果抽取](b18-prompt.md)
- [会话所有权的三种存储模式](b19-topic45.md)
- [原子替换与目录 fsync 的持久化](b20-fsync.md)
- [对话持久化与陈旧会话清理](b21-topic47.md)

### G 连接器、租户与知识过滤

- [BaseConnector 契约与插件注册](b22-base-connector.md)
- [Google Drive 快捷方式与 BFS 展开](b23-google-drive.md)
- [OneDrive 增量与订阅续订](b24-one-drive.md)
- [ACL 到 allowed_users、groups 与 principal labels](b25-a-c-l-allowed-users.md)
- [组角色与 principal 的缓存失效](b26-principal.md)
- [连接器 OAuth 配置热缓存](c01-o-auth.md)
- [知识过滤的 active source count](c02-active-source.md)
- [collections 标签在摄取中携带](c03-collections.md)

### H 平台、网关与运维

- [provider:model 的路由消歧](c04-provider-model.md)
- [LLM 网关的错误安全边界](c05-l-l-m.md)
- [模型目录与能力标记](c06-topic58.md)
- [API Key 的 HMAC 与双哈希兼容](c07-a-p-i-key.md)
- [MCP streamable HTTP 的工具暴露](c08-m-c-p-streamable.md)
- [权限依赖与租户身份](c09-topic61.md)
- [trace span 与内容脱敏](c10-trace-span.md)
- [运行时迁移链](c11-topic63.md)
- [默认文档摄取与升级重灌](c12-topic64.md)
- [命令行引导与启动检查](c13-topic65.md)

## 关键取舍

本清单按「一页一特性」铺开，代价是同一机制链的上下游被拆到相邻页里，读者需要按分组顺序连着读才能看到完整时序；收益是每页只回答一个问题，检索与引用时有明确边界。

## 源码落点

源码仓库：`https://github.com/langflow-ai/openrag`。各页的具体文件与符号见该页的 `源码落点` 一节。

## 参考

- [openrag_main 源码仓库](https://github.com/langflow-ai/openrag)
- [DeepSeek Harness wiki 字段契约](https://github.com/yinchengwang/projects/blob/main/docs/wiki/wiki-schema.md)

## 与主核 / AI 的关系

本仓主数据库内核是从零实现的多模态数据库。openrag_main 的页面用于机制对照，比较时应明确接口、事务语义、存储表示与恢复保证的差异；AI 生成的导航不能代替对指定 checkout 源码及版本的核对。
