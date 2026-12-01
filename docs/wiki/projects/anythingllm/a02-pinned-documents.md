---
project: anythingllm
feature: pinned-documents
title: 固定文档的 token 预置
page_type: feature
schema_version: 1
refs:
  - path: server/utils/DocumentManager/index.js
    symbols: [DocumentManager, pinnedDocuments, pinnedDocs, isWithin, documentsPath, maxTokens]
---
## 一句话职责

在工作区聊天前，把用户「固定」的文档按 token 预算读进上下文，并拒绝越界路径与缺失字段的坏文件。

## 机制是什么

AnythingLLM 的工作区允许用户把某些文档标记为 pinned（固定）。这些文档不参与向量相似度排序，而是在每次聊天时**无条件前置**到上下文。`DocumentManager` 就是这条路径的守门人：

- `pinnedDocuments()` 查 Prisma 的 `Document.where({ workspaceId, pinned: true })`，拿到的是数据库记录；
- `pinnedDocs()` 把记录的 `docpath` 逐个转成磁盘路径，读取缓存的 JSON 解析结果；
- `maxTokens` 控制总预算，默认 `Number.POSITIVE_INFINITY`，聊天侧会传入 `LLMConnector.promptWindowLimit()`。

这个设计的意图很直接：**固定文档是用户明确表达的「必须看」信号**，不能让检索算法把它挤掉。但它也带来风险——如果固定文档很大，会吃掉整个提示窗口。所以 `pinnedDocs()` 里有三道防线：路径必须在 documents 目录内、必须有 `pageContent` 和 `token_count_estimate` 字段、累计 token 不能超预算。

## 怎么实现的

`documentsPath` 在模块加载时确定：开发环境用 `path.resolve(__dirname, '../../storage/documents')`，生产环境用 `path.resolve(process.env.STORAGE_DIR, 'documents')`。构造函数把它存到 `this.documentStoragePath`。

`pinnedDocs()` 的核心是一个 `for await (const docPath of docPaths)` 循环，每次迭代做四件事：

1. `path.resolve(this.documentStoragePath, docPath)` 得到绝对路径；
2. `isWithin(this.documentStoragePath, filePath)` 检查是否仍在 documents 目录内，越界就打日志「Skipping document - pinned source path is outside of the documents folder.」并 `continue`；
3. `JSON.parse(fs.readFileSync(filePath, ...))` 后检查 `data.hasOwnProperty('pageContent')` 与 `token_count_estimate`，缺任一就打日志跳过；
4. `if (tokens >= this.maxTokens)` 跳过，否则 `pinnedDocs.push(data); tokens += data.token_count_estimate || 0`。

整个循环包在 `try {} catch {}` 里——**任何单个文件的读取/解析失败都被静默吞掉**，不会让整个聊天请求失败。循环结束后日志汇总「Found N pinned sources - prepending to content with ~T tokens of content.」

注意 `tokens >= this.maxTokens` 是**先判断后累加**：所以预算是「严格小于」语义，最后一个可能让总量刚好等于预算的文档会被跳过。这是保守做法，为生成留出余量。

## 关键取舍

**源码事实：** `server/utils/DocumentManager/index.js`（79 行）定义 `class DocumentManager`，构造函数 `{ workspace = null, maxTokens = null }` 里 `this.maxTokens = maxTokens || Number.POSITIVE_INFINITY`；`pinnedDocuments()` 用 `require("../../models/documents")` 的 `Document.where({ workspaceId: Number(this.workspace.id), pinned: true })`；`pinnedDocs()` 里 `isWithin` 失败时日志原文「Skipping document - pinned source path is outside of the documents folder.」；缺字段时日志「Could not find page content or token_count_estimate in pinned source.」；超预算时「Token limit of ${this.maxTokens} has already been exceeded by pinned documents.」；`catch {}` 空捕获。

**架构推论：** 「固定文档无条件前置」把用户显式意图置于检索排序之上，是可解释性的胜利，但代价是可能挤占生成空间。

**架构推论：** 「路径 containment 检查」防的是目录穿越——pinned 的 docpath 来自数据库，若被污染成 `../../etc/passwd`，`isWithin` 是最后一道闸门。

**架构推论：** 「空 catch」保证可用性但牺牲可观测性：坏文件被跳过却不留结构化原因，排查只能靠那三条日志。

**架构推论：** 「严格小于预算」用先判后加实现，天然为回答生成留了一点余量。

**而有一处主核明显更强：「预算执行要可验证」。** 这里 token 估计来自文件里的 `token_count_estimate`（生成期写入的估算值），没有在读取时重新计算；PG 的 `EXPLAIN ANALYZE` 会给出真实行数与缓冲区命中，而 `pg_stat_activity` 能看到当前查询的实际内存使用——**估算 vs 实测**的差距在这里没有闭环。

对 agent 工程最直接的价值有五条。其一，**「显式意图优先于检索排序」**：agent 的用户指定上下文要无条件注入。其二，**「路径 containment 必须校验」**：agent 读取文件时防目录穿越。其三，**「上下文预算要有硬上限」**：agent 的固定上下文不能无限增长。其四，**「失败要留结构化原因」**：agent 跳过输入时要能解释。其五，**「估算与实测要闭环」**：agent 的 token 预算要用实际计数校验。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/DocumentManager/index.js` | `DocumentManager` | 固定文档管理器（79 行） |
| `server/utils/DocumentManager/index.js` | `pinnedDocuments` | 查库取 pinned 记录 |
| `server/utils/DocumentManager/index.js` | `pinnedDocs` | 读磁盘 JSON 并夹逼预算 |
| `server/utils/DocumentManager/index.js` | `isWithin` | 路径越界检查 |
| `server/utils/DocumentManager/index.js` | `documentsPath` / `maxTokens` | 存储根与 token 预算 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [DocumentManager 源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/DocumentManager/index.js)
- [OWASP 路径穿越防护](https://owasp.org/www-community/attacks/Path_Traversal)
- [PostgreSQL EXPLAIN 文档](https://www.postgresql.org/docs/current/sql-explain.html)

## 与主核 / AI 的关系

`DocumentManager` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**显式固定的数据如何安全地进入执行上下文**」这个问题上同构。

**「固定文档前置」对应 PG 的 `pg_hint_plan` 与 `SET enable_seqscan`。** 用户显式固定文档，等于告诉执行器「这张表必须走这条路径」，不交给优化器自由选择；PG 的 hint 同样是用户对执行计划的显式干预。

**「路径 containment 检查」对应 PG 的 `search_path` 与 `pg_locks`。** `isWithin` 防止读越界，与 PG 用 schema 边界限制对象解析同构——**「名字必须落在允许的命名空间里」**。

**「token 预算」对应 PG 的 `work_mem` 与 `statement_timeout`。** `maxTokens` 限制上下文总量，与 PG 限制单次操作资源上限同构；不同的是 PG 超限会直接报错，这里只是跳过文档。

**「空 catch」对应 PG 的 `ERROR` vs `WARNING` 分级。** 静默跳过相当于把 ERROR 降级成什么都不做，主核的 `RAISE WARNING` 至少会留痕——**可观测性差距**。

**「估算 token 未复核」对应 `EXPLAIN ANALYZE` 与 `EXPLAIN` 的区别。** 前者执行并给出真实统计，后者只给计划；这里只信文件里预存的估算值，没有像 `EXPLAIN ANALYZE` 那样实测。

对 agent 工程的价值：其一，**「显式意图优先」**：用户指定上下文无条件注入。其二，**「路径 containment」**：防目录穿越。其三，**「上下文硬预算」**：固定上下文不能无限增长。其四，**「失败留结构化原因」**：跳过输入要可解释。其五，**「估算与实测闭环」**：用真实计数校验 token。
