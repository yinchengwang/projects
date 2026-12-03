---
project: memgraph
feature: bolt-session
title: Bolt 会话状态机与分块编解码
page_type: feature
schema_version: 1
refs:
  - path: src/communication/bolt/v1/session.hpp
    symbols: [Session, SessionException, Execute_]
  - path: src/communication/bolt/v1/state.hpp
    symbols: [State]
  - path: src/communication/bolt/v1/encoder/encoder.hpp
    symbols: [Encoder, MessageRecord, MessageSuccess, MessageFailure]
---
## 一句话职责

把客户端字节流按 Bolt 协议解成一个个请求，交给会话状态机处理，再把响应编码成带分块标记的消息写回；同一套机制支持多版本 Bolt 与鉴权/错误/查询等状态转换。

## 机制是什么

`src/communication/bolt/v1/state.hpp` 把协议会话建模成枚举 `State`：`Handshake`（协商版本）、`Init`（初始化/鉴权）、`Idle`（等待 RUN）、`Parsed`（AST 已解析但未准备计划）、`Result`（持有 RUN 结果等待 PULL/DISCARD）、`Error`（等客户端正确处理错误后回 Idle）、`Close`（虚拟状态，表示数据损坏需关闭连接）。注释明确这些状态「只在 Session 内部使用」，各状态的执行函数住在 `states/` 子目录。

`Session` 用模板参数接收输入/输出流，内部持有 `decoder_`、`encoder_`、`ChunkedDecoderBuffer` / `ChunkedEncoderBuffer`、`version_`、`state_` 与 `session_uuid_`。构造函数生成 UUID 并记录 login timestamp。`Execute_(TImpl &impl)` 是主循环：先处理 Handshake（调整输入缓冲以容纳完整 chunk、校验握手长度、调用 `StateHandshakeRun`、再用协商出的 major 版本更新 decoder/encoder），然后处理 `Parsed` 重入（调用 `HandlePrepare`），接着按 chunk 边界循环 switch 状态到对应 `State*Run` 函数。

状态机有两个值得注意的设计。`Parsed` 是一个「yield 点」：第一次看到查询时解析完就 `return true`（还有数据要处理），让上层根据优先级重新调度；注释说「解析优先级最高，因为不知道什么查询进来」。这把解析与计划准备拆成两个阶段，避免高优先级任务被长计划阻塞。`Close` 在每轮 select 后统一检查，保证损坏数据立即断开。

## 怎么实现的

分块由 `ChunkedDecoderBuffer::GetChunk()` 与 `ChunkedEncoderBuffer::FlushFinalized()` 负责。`GetChunk()` 返回 `ChunkState::{Partial, Whole, Ready}`——`Whole` 表示读到一个 chunk 但还要继续读 0x00 0x00 结束标记，`Ready` 才进入状态分发。`Session` 最后调用 `FlushFinalized()` 把这一批输入产生的所有延迟响应一次写出；若失败则置 `Close` 并抛 `SessionException`，注释解释这镜像了「立即写失败」的路径，避免静默丢响应。

编码器层 `src/communication/bolt/v1/encoder/encoder.hpp` 的 `Encoder` 继承 `BaseEncoder`，提供 `MessageRecordHeader(n_values)` / `MessageRecordAppendValue` / `MessageRecordFinalize` / `MessageRecord(values)`、`MessageSuccess(metadata)`、`MessageFailure(metadata)`、`MessageIgnored()` 等 Bolt 消息方法。`BaseEncoder` 还负责按 major 版本选择时间类型编码（如 `WriteLegacyZonedDateTime` 与 `WriteV5ZonedDateTime`），`UpdateVersion` 让同一个 encoder 服务多版本协议。

`states/handshake.hpp`、`init.hpp`、`executing.hpp`、`error.hpp`、`handlers.hpp` 分别实现各状态的具体逻辑；`ReadDB` 等辅助函数处理跨 Bolt 版本的数据库名传递差异。

## 关键取舍

**源码事实：** `Parsed` 状态解析后主动 `return true` 让出执行；`Close` 在所有状态分发后统一检查；响应通过 `FlushFinalized()` 批量写出。

**架构推论：**

- 把解析与准备拆两阶段，让查询优先级调度有机会插队，提升交互延迟。
- 批量 flush 减少系统调用次数，但失败时必须整批回滚连接状态。
- 版本号注入编解码器而不是复制整套实现，支持多 Bolt 版本且避免代码分叉。
- 状态枚举带 `Close` 虚拟态，让「协议错误」与「业务错误」走不同恢复路径。
- 会话 UUID 与 login timestamp 内建，便于可观测性与会话终止管理。

**而有一处主核明显更强：** `engine/db/` 的协议适配层（`spi`）只做薄的 API 转换，不承载调度状态；Memgraph 的 `Session` 同时承担分块、状态机、优先级让出与批量 flush，职责较重——agent 修改协议行为时要同时理解网络与执行两层，主核的薄适配层更易定位问题。

## 源码落点

- `src/communication/bolt/v1/session.hpp`：`Session`、`Execute_` 主循环、`Parsed` 让出逻辑与批量 flush。
- `src/communication/bolt/v1/state.hpp`：七个状态枚举及其注释。
- `src/communication/bolt/v1/encoder/encoder.hpp` / `base_encoder.hpp`：`MessageRecord` / `MessageSuccess` / `MessageFailure` 与版本感知编码。
- `src/communication/bolt/v1/states/`：握手、鉴权、执行、错误各状态的实现文件。

## 参考

- [Bolt 协议规范](https://7687.org/bolt/bolt-protocol.html)
- [Neo4j Cypher Bolt 驱动文档](https://neo4j.com/docs/driver-manual/current/)

## 与主核 / AI 的关系

1. **状态机显式化**：七个状态都有注释与独立处理函数；agent 构建多轮对话流程时应显式建模状态，而不是靠一堆布尔标志隐式判断。
2. **长任务设 yield 点**：`Parsed` 后主动返回，让优先级调度介入；agent 执行多步计划时也应在阶段边界让出，给取消/高优先级任务留窗口。
3. **批量写入要成对处理失败**：`FlushFinalized` 失败即置 Close；agent 批量提交工具调用时要为整批失败准备统一的回滚路径。
4. **版本注入而非复制**：`UpdateVersion` 让一套编解码器服务多版本；agent 适配不同模型/工具接口时应注入差异参数，而不是复制整段流程。
5. **对照 `engine/db/`**：主核的 `spi` 是薄适配层，Memgraph 的 Session 兼有调度职责；agent 设计接入层时应尽量把协议解析与业务调度拆开，降低心智负担。
