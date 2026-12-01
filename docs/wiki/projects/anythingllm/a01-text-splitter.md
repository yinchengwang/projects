---
project: anythingllm
feature: text-splitter
title: 带元数据头的切块器
page_type: feature
schema_version: 1
refs:
  - path: server/utils/TextSplitter/index.js
    symbols: [TextSplitter, RecursiveSplitter, determineMaxChunkSize, buildHeaderMeta, stringifyHeader, splitText, PLUCK_MAP]
---
## 一句话职责

把文档切成检索块时，把来源/发布时间等元数据头注入每一个块，并把块长度夹逼在嵌入模型允许的上限内。

## 机制是什么

切块是 RAG 摄取的第一道闸门。AnythingLLM 的 `TextSplitter` 并不自己实现切分算法，而是做三件「外围纪律」：

1. **长度夹逼**：`determineMaxChunkSize(preferred, embedderLimit)` 把用户偏好的 chunkSize 与嵌入模型硬上限取较小值，超出时打印 WARN 并回落；
2. **元数据注入**：`buildHeaderMeta` 用 `PLUCK_MAP` 从文档 metadata 里挑字段——`title` 改名为 `sourceDocument`、`published` 原样保留、`chunkSource` 只在以 `link://` 或 `youtube://` 开头时才剥前缀变成 `source`；
3. **文本包装**：`stringifyHeader` 把挑出的字段拼成 `<document_metadata>\nkey: value\n</document_metadata>\n\n`，再叠加 `chunkPrefix`（部分嵌入模型要求的前缀）。

因此检索块不是「裸文本」，而是自带来源声明的文本。`chunkSource` 的前缀白名单是刻意的：只有能从 URL/视频链接里还原出真实来源时才写 `source`，否则留空，避免把 `file://` 这种本地路径污染进提示词。

## 怎么实现的

`constructor(config = {})` 保存配置后立刻调用私有方法 `#setSplitter(config)`，返回的 splitter 存在私有字段 `#splitter` 里。`#setSplitter` 的关键逻辑是：

- `chunkSize` 为 null/NaN 时取 1000；`chunkOverlap` 默认为 20；
- 如果 `preferredOverlap >= chunkSize`，用 `Math.max(0, Math.min(20, chunkSize - 1))` 兜底，并打 WARN「Chunk overlap of X is not smaller than chunk size of Y」；
- 先算 `chunkHeader = this.stringifyHeader()`，若非空则警告「chunkHeader of N chars is prepended to each chunk - chunks may be up to chunkSize + N chars」；
- 最终 `return new RecursiveSplitter({ chunkSize, chunkOverlap, chunkHeader })`。

`RecursiveSplitter` 是 LangChain `RecursiveCharacterTextSplitter` 的薄包装：`_splitText(documentText)` 在无 header 时直接 `engine.splitText(documentText)`；有 header 时先 `engine.splitText`，再 `engine.createDocuments(strings, [], { chunkHeader })`，最后 `.filter(doc => !!doc.pageContent).map(doc => doc.pageContent)`。`TextSplitter.splitText()` 只是把调用转发给 `#splitter._splitText()`。

这里有一处容易忽略的顺序：**先切分，再把 header 附加到每个切块**。所以 header 不参与相似度计算时的文本长度累积，但会在检索命中后被送进 LLM 上下文——这是「检索文本紧凑、生成上下文带出处」的分离。

## 关键取舍

**源码事实：** `server/utils/TextSplitter/index.js`（227 行）定义 `class TextSplitter`，私有字段 `#splitter`；`determineMaxChunkSize(preferred = null, embedderLimit = 1000)` 的原文是「Will use ${embedderLimit}.」；`buildHeaderMeta` 内 `PLUCK_MAP` 把 `chunkSource` 的合法前缀限定为 `["link://", "youtube://"]`，注释原话「we can add the URL as its source in the metadata so the LLM can use it for context」；`stringifyHeader` 产出 `<document_metadata>` 包裹的块；`#setSplitter` 的 overlap 兜底原文「Chunk overlap of ${preferredOverlap} is not smaller than chunk size of ${chunkSize}. Will use an overlap of ${chunkOverlap}.」；`RecursiveSplitter._splitText` 用 `createDocuments(strings, [], { chunkHeader })` 后过滤空 `pageContent`。

**架构推论：** 「切块器不实现算法」让替换 LangChain 实现不需要改上层摄取流程，代价是行为被第三方库的版本绑定。

**架构推论：** 「chunkSize 与 embedderLimit 取小」把模型硬约束前移到摄取期，避免向量化阶段才失败；但 header 长度不计入 chunkSize，实际块长会超出，代码用 WARN 而非硬拦。

**架构推论：** 「来源前缀白名单」是数据质量门禁：只有可解析为外部 URL 的 `chunkSource` 才变成 `source`，本地文件路径被主动排除。

**架构推论：** 「先切分后加头」让检索与展示使用不同粒度的文本，是对「索引键 vs 用户可见内容」的朴素实现。

**而有一处主核明显更强：「长度约束要能被验证」。** `determineMaxChunkSize` 只是取 min 并打日志，最终块长（含 header）没有断言；PG 的 `numeric(10,2)` 或 `CHECK (length(text) <= 1000)` 会在写入时直接拒绝越界值。

对 agent 工程最直接的价值有五条。其一，**「外部模型的硬限制要在入口夹逼」**：agent 的工具参数要在调用前校验。其二，**「元数据即上下文」**：agent 的检索块要自带来源，不要事后补。其三，**「来源白名单」**：agent 的证据只暴露可解释的来源。其四，**「长度约束要能被验证」**：agent 的上下文预算要有写入期断言。其五，**「日志能解释降级」**：agent 的兜底行为必须留痕。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `server/utils/TextSplitter/index.js` | `TextSplitter` | 切块器入口类（227 行） |
| `server/utils/TextSplitter/index.js` | `determineMaxChunkSize` | 偏好长度与嵌入上限取小 |
| `server/utils/TextSplitter/index.js` | `buildHeaderMeta` / `PLUCK_MAP` | 挑选并改名元数据字段 |
| `server/utils/TextSplitter/index.js` | `stringifyHeader` | 生成 `<document_metadata>` 头 |
| `server/utils/TextSplitter/index.js` | `RecursiveSplitter` / `splitText` | LangChain 切分薄包装 |

## 参考

- [AnythingLLM 源码仓库](https://github.com/Mintplex-Labs/anything-llm)
- [TextSplitter 源码](https://github.com/Mintplex-Labs/anything-llm/blob/master/server/utils/TextSplitter/index.js)
- [LangChain RecursiveCharacterTextSplitter 文档](https://js.langchain.com/docs/how_to/recursive_text_splitter/)
- [PostgreSQL 约束文档](https://www.postgresql.org/docs/current/ddl-constraints.html)

## 与主核 / AI 的关系

`TextSplitter` 与主核（多模态数据库内核 `engine/db/`，PostgreSQL 风格）在「**如何把外部约束内化成写入前的纪律**」这个问题上同构。

**「块长度夹逼」对应 PG 的类型约束与 `CHECK`。** `determineMaxChunkSize` 用 `Math.min(preferred, embedderLimit)` 把模型上限内化到切块阶段；PG 则用 `numeric(10,2)`、`CHECK (length(text) <= 1000)` 在写入时拒绝越界。两者都把「下游会炸」的错前移，但 PG 是强制拒绝，TextSplitter 只是取小 + 打 WARN——**约束强度差一档**。

**「元数据头注入」对应 PG 的系统列与 `TOAST`。** 每个块都携带 `<document_metadata>`，类似 PostgreSQL 每行附带的 `tableoid`/`ctid` 系统列；而 header 让块变长、可能触发 TOAST 式的溢出——代码打 WARN 说「chunks may be up to chunkSize + header.length」正是这个现象。

**「来源前缀白名单」对应 PG 的枚举类型与域约束。** `PLUCK_MAP` 只认 `link://`/`youtube://`，与 PG 的 `CREATE DOMAIN ... CHECK (VALUE LIKE 'link://%')` 同构——**「可解释的来源才允许写入」**。

**「先切分后加头」对应 PG 索引键与堆表行的分离。** 索引用紧凑键查找，堆表行携带完整数据；这里检索文本与喂给 LLM 的文本粒度不同。

**「日志能解释降级」对应 `pg_settings.source` 的取值溯源。** overlap 被兜底、chunkSize 被夹逼都打 WARN，与 PG 记录配置来源同构——**「系统为什么这样」必须能回答**。

对 agent 工程的价值：其一，**「外部硬限制入口夹逼」**：agent 调用前校验工具参数。其二，**「元数据即上下文」**：检索块自带来源。其三，**「来源白名单」**：只暴露可解释来源。其四，**「长度约束写入期断言」**：上下文预算不能只靠日志。其五，**「降级留痕」**：兜底行为必须可审计。
