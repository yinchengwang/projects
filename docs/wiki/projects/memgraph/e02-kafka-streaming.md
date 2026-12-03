---
project: memgraph
feature: kafka-streaming
title: Kafka 流消费与查询注册
page_type: feature
schema_version: 1
refs:
  - path: src/integrations/kafka/consumer.hpp
    symbols: [Message, Consumer, ConsumerInfo, ConsumerRebalanceCb]
  - path: src/query/stream/streams.hpp
    symbols: [Streams, StreamInfo, StreamStatus, CommonStreamInfo]
---
## 一句话职责

把 librdkafka 的原始消息包装成安全的 C++ 视图，并由 `Streams` 管理器把这些消费流注册为 Cypher 可查询的对象，支持创建、启动、停止、恢复与删除。

## 机制是什么

`src/integrations/kafka/consumer.hpp` 的 `Message` 是对 `RdKafka::Message` 的窄包装。文件开头那段注释解释了动机：librdkafka 的消息对象可能代表错误而非真消息，某些 getter 在错误时返回垃圾数据；`Message` 确保包装的是有效消息。它把 key/topic/payload 统一成 `std::span<const char>` / `std::string_view` 的零拷贝视图，避免 C API 里 `void *` + 长度的不安全用法。`Timestamp()` 的注释还提醒时间戳语义取决于 Kafka 集群配置（创建时间或追加日志时间），且当前集成不支持多集群。

`ConsumerInfo` 汇总创建消费者所需的一切：consumer name、topics、consumer group、bootstrap servers、批处理间隔与大小、public/private 配置映射。`Consumer` 继承 `RdKafka::EventCb` 以监听错误事件；`Start()` 启动一个线程 poll 所有 topic，`StartWithLimit(limit_batches, timeout)` 限定批次与超时，`Stop()` / `StopIfRunning()` 停止，`Check(...)` 做同步 dry-run——注释强调 dry-run 不产生持久影响，消息同步拉取，函数返回即测试结束。还有 `SetConsumerOffsets`、`IsRunning`、`SetThreadFactory` 等管理能力。

`src/query/stream/streams.hpp` 的 `Streams` 是「管理 Kafka 消费者」的总管。注释说它「负责所有查询支持的操作」：构造时接收持久化目录与 arena pool；`RestoreStreams(db, interpreter_context)` 以 best-effort 方式从持久化元数据恢复——失败只记日志不抛异常，之前在跑的流恢复后自动启动。`Create(name, info, owner, db, ctx)` 连接服务器获取元数据后建消费者，并保证同名流不重复。`Drop` / `DropAll`、`Start` / `StartWithLimit` / `Stop` / `StartAll` / `StopAll` 提供完整生命周期。

## 怎么实现的

`StreamInfo<T>` 是一个 traits 模板：`StreamInfo<void>::Type = CommonStreamInfo`，`StreamInfo<TStream>::Type = TStream::StreamInfo`，`StreamInfoType<T>` 简化引用。`StreamStatus<T>` 则把 name、type、is_running、info、owner、owner_roles 打成一个状态包——owner 与角色列表说明流带有权限归属。`TransformationResult = std::vector<std::vector<TypedValue>>` 是消息经变换后的结果形态，直接对接查询执行层的 `TypedValue`。

`Streams` 的持久化目录保存流元数据；`RestoreStreams` 的 best-effort 语义意味着元数据损坏时宁可丢流也不让数据库启动失败。`Create` 的注释明确会检查同名冲突并在 Kafka consumer 创建失败时抛 `StreamsException`。运行时消费由后台线程完成，变换结果通过 `InterpreterContext` 执行——这与 a02 的会话上下文打通，让流数据像普通查询结果一样被 Cypher 处理。

`ConsumerRebalanceCb` 处理 Kafka consumer group 的分区再均衡；`ConsumerInfo` 把 public/private 配置分开，便于把凭据类配置与可展示配置隔离。

## 关键取舍

**源码事实：** `Message` 用 span/string_view 做零拷贝视图；`RestoreStreams` best-effort 失败只记日志；`Check` 明确「synchronous dry-run，无持久效果」。

**架构推论：**

- 窄包装把不安全 C API 收敛到一处，业务层只见安全视图。
- 流状态可持久化并在重启后恢复，但恢复失败不阻断启动——可用性优先于完整性。
- dry-run 与真实 Start 分离，方便在不提交 offset 的前提下验证变换逻辑。
- 流带 owner/roles，把权限模型从查询层延伸到外部数据源。
- traits 模板让不同流类型共享管理器，新增流源只需提供自己的 `StreamInfo`。

**而有一处主核明显更强：** `engine/db/` 的索引/模态度量通过统一 catalog 暴露，没有「外部数据源状态持久化」这条链；Memgraph 的流状态分散在持久化目录、Kafka consumer offset 与 InterpreterContext 三处，agent 排查「流没恢复」时要同时看三处，主核的状态面更集中。

## 源码落点

- `src/integrations/kafka/consumer.hpp` / `.cpp`：`Message` 安全视图、`ConsumerInfo`、`Consumer`、`ConsumerRebalanceCb` 与 dry-run 实现。
- `src/query/stream/streams.hpp` / `.cpp`：`Streams` 生命周期方法、`StreamInfo` traits、`StreamStatus` 与持久化恢复。
- `src/query/stream/sources.hpp`：流源类型枚举与公共信息定义。
- `src/integrations/pulsar/consumer.hpp`：Pulsar 消费者，展示同一套 traits 如何接第二种流源。

## 参考

- [Apache Kafka 官方文档](https://kafka.apache.org/documentation)
- [Memgraph 流处理文档](https://memgraph.com/docs/data-streams)

## 与主核 / AI 的关系

1. **给危险 API 套窄包装**：`Message` 把可能含错误的 librdkafka 对象转成保证有效的 span 视图；agent 调用外部 SDK 时应先做一层防御性封装，再交给业务层。
2. **恢复失败降级而非阻断**：`RestoreStreams` best-effort 让数据库先可用；agent 加载可选配置/插件时也应有「失败只告警不崩」的策略。
3. **dry-run 与真实执行分离**：`Check` 无持久效果，便于验证；agent 执行有副作用的批量工具前，应提供等价的预演接口。
4. **敏感配置分层**：`public_configs` / `private_configs` 隔离凭据；agent 记录工具参数时应把密钥类字段标记为不可输出。
5. **对照 `engine/db/`**：主核的 catalog 集中暴露所有状态，Memgraph 的流状态跨持久化目录/Kafka/解释器三处；agent 排查跨系统状态时要逐层核对，不要假设单一真相源。
