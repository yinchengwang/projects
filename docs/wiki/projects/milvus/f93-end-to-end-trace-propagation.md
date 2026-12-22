---
project: milvus
feature: end-to-end-trace-propagation
title: 端到端追踪：写入、压缩、查询各自的上下文边界
page_type: feature
schema_version: 2
refs:
  - path: pkg/mlog/context.go
    symbols: [logContext, WithFields, withFields, GetPropagated]
  - path: pkg/mlog/field_enum.go
    symbols: [OptPropagated, FieldTraceID, FieldSpanID, FieldSegmentID, keyTraceID, restoreWellKnownLogKey]
  - path: pkg/mlog/interceptor.go
    symbols: [MetadataPrefix, UnaryServerInterceptor, StreamServerInterceptor, UnaryClientInterceptor, extractPropagated, injectPropagated]
  - path: pkg/streaming/util/message/trace.go
    symbols: [StartSpanForMessage, buildMessageSpanAttributes, InjectTraceContext, OverwriteTraceContext, ExtractTraceContext, extractSpanContextFromProperties, encodeTraceContextHeader]
  - path: pkg/streaming/util/message/properties.go
    symbols: [RProperties, messageTraceContext]
  - path: pkg/streaming/util/message/message_impl.go
    symbols: [messageImpl, immutableMessageImpl, injectTraceContext, overwriteTraceContext, IntoMessageProto]
  - path: pkg/streaming/util/message/marshal_log_object.go
    symbols: [immutableMessageImpl, marshalSpecializedHeader]
  - path: internal/streamingnode/server/wal/adaptor/wal_adaptor.go
    symbols: [walAdaptorImpl, appendOne, computeChunkPayloadSize]
  - path: internal/streamingnode/client/handler/producer/produce_grpc_client.go
    symbols: [produceGrpcClient, SendProduceMessage]
  - path: internal/streamingnode/client/handler/consumer/consumer_impl.go
    symbols: [consumerImpl, startDistConsumeSpanForMessage, overwriteTxnMessagesTraceContext, handleTxnMessage]
  - path: internal/querynodev2/segments/search.go
    symbols: [searchSegmentsWithRetry, searchSegmentsAttempt]
  - path: internal/querynodev2/segments/retrieve.go
    symbols: [retrieveOnSegments]
  - path: internal/querynodev2/pipeline/insert_node.go
    symbols: [insertNode, addInsertData]
  - path: internal/querynodev2/delegator/delegator.go
    symbols: [shardDelegator, organizeSubTask, executeSubTasks]
  - path: internal/storage/binlog_reader.go
    symbols: [BinlogReader, NextEventReader, WithReaderDecryptionContext]
  - path: internal/datanode/compactor/mix_compactor.go
    symbols: [compact]
---

# 端到端追踪：写入、压缩、查询各自的上下文边界

## 先讲个场景

一批向量已经写入，用户随即报告某条搜索记录异常。值班同学想在 Proxy、StreamingNode、对象存储里的 binlog、DataNode 的整理任务和 QueryNode 之间接上这条线。期望很直观：知道一次写入的链路号，就能在所有节点的日志里搜到同一个值，再从同一张记录追到压缩产物和最后一次查询。

读代码时却出现三种不同的线索：RPC 的日志上下文会累积字段并跨服务传播；WAL 消息有一个 `_tc` 属性，其中是 TraceID、SpanID 和 Flags；存储读文件和整理任务则另有集中生命周期日志。它们有关联的入口，但不共享一个自动维护的“数据血缘表”。尤其不能从一次插入的 TraceID 推出压缩和查询的 TraceID 必然相同。同一批记录在查询阶段可能因为重新划分段获得新的定位字段；即使能确认某次读取命中了旧写入所在的段，监控页面上的两个调用也未必有相同链路。理解这些字段放在哪里、何时沿用、何时换成新值，比记一个检索命令更重要。

<figure class="wiki-viz" data-viz="milvus-trace-wal-handoff" data-kind="sequence-diagram" data-title="一条 WAL 消息的链路标识：编码、覆盖与提取"></figure>

## 一句话职责

这一组机制负责让**一次调用链的观测上下文**越过进程与异步边界：`mlog` 用 `context.Context` 附加结构化字段，并仅按显式标记传播到 gRPC metadata；`message` 包用保留属性 `_tc` 把当前 span 的子集写进 WAL 消息，接收端恢复远程 span。它不负责证明哪些数据行产生了哪个输出，也不替执行器生成一条从插入到整理和查询的永久业务关联号。清单里的“每批数据带链路标识贯穿查询”应改写为有条件的观测上下文传递：消息包装、事务/上下文提取以及调用方是否启动有效 span，都会改变结果。

## 机制是什么

### 两种独立的身份：调用链与环境字段

这里采用的是自己的 `pkg/mlog`，并没有另存一份追踪库。调用上下文和日志上下文是两个世界：`context.Context` 决定取消及截止时间，`mlog.WithFields` 在它的键下再挂一层 `logContext`。`WithFields` 把新字段追加到旧字段后面，旧切片复制到新切片，不改父上下文。`FieldTraceID`、`FieldSegmentID` 的快捷构造只是统一名称；一个用于标识调用，一个用于定位逻辑数据单位。日志可以同时记录 `collectionID`、`segmentID`、`channel`，缺少 `traceID` 并不会让这个日志丢失段归属。

gRPC 的日志传播也不和 WAL 属性混在一起。`mlog.UnaryClientInterceptor` 只把 `OptPropagated()` 字段注入出站 metadata；`UnaryServerInterceptor` 只提取带 `mlog-` 前缀的字段，并追加服务自己的 `module`。未标记的普通字段仍在这个进程的日志里有效，但不会随下一次 RPC 自动到另一端。跨节点看日志时，“服务端可用”和“客户端已经发出”是两条不同命题。

### 一个保留属性，装着三个标量

`messageTraceContext` 的键字面值是 `_tc`。写入路径并不把整个 `context.Context` 塞进消息，只用 `trace.SpanContextFromContext(ctx)` 取合法 span，把 TraceID、SpanID、TraceFlags 构造为 `TraceContextHeader`，序列化得到属性字符串。读回时先解码，验证两个 ID 的长度分别为 16 字节和 8 字节，再以 `Remote: true` 构造 SpanContext。`ExtractTraceContext` 返回带远程父 span 的新上下文；若键缺失、内容格式错误、结构校验不过，就原样返回入参，不打断业务处理。

这层设计刻意窄：没有在 header 中保存 Baggage、全部日志字段、请求入参或 payload。消息的 `Properties` 和字段 `_tc` 是持久化载体，`TraceContextHeader` 产物是具体子集编码。所以 `traceparent` 的上下文字段不是本篇的 WAL 格式，不能把网关的字符串直接当作 `_tc` 使用。

<figure class="wiki-viz" data-viz="milvus-trace-artifact-map" data-kind="graph-relate" data-title="同一输入在日志、RPC 与 WAL 中留下不同的证据"></figure>

### 失败或缺失时继续工作

`shouldTraceMessage` 排除空消息和 `MessageTypeTimeTick`。即便消息的属性表除了 `_tc` 还多了说明文字，那些文字也不是追踪头的合法字段。只有保留键里的编码结构被完整解码且标识长度合法，才恢复出调用上下文。`ExtractTraceContext` 注释直接说明追踪永远不是正确性依赖。`StartSpanForMessage` 在未配置录制器时也会得到不可录制的 span，属性填充前先检查 `IsRecording`；因此不报告遥测时，不必额外承担消息属性枚举的工作。不过一个有效 span 并不等于后端的采样决定：能否看到后端 span、有哪些字段，还要看 OTel 配置与采样器。

## 数据结构长什么样

### 三套承载器和它们能装什么

| 对象 | 所在位置 | 关键内容 | 存续范围与含义 |
|---|---|---|---|
| `logContext` | `pkg/mlog/context.go` | `fields []Field`、缓存 `logger *zap.Logger` | 挂在 Go Context 上，复制式累积；可标记一部分字段用于 RPC |
| `RProperties` | `pkg/streaming/util/message/properties.go` | `map[string]string`，只读接口 `Get`、`Exist`、`ToRawMap` | WAL 消息的元数据，保留键之间平权；`_tc` 是其中一个键 |
| `messagespb.TraceContextHeader` | `pkg/streaming/util/message/trace.go` | 16 字节 TraceId、8 字节 SpanId、Flags | `_tc` 解码出的有效子集，提取后映射成 OTel SpanContext |

`logContext` 的日志字段是 `Field`，而 `string`、`int64`、`uint64` 等类型在出站时编码进 metadata 键名。`OptPropagated()` 是创建已知日志字段时的选项，不是向任意 map 添一个布尔键。`injectPropagated` 从上下文字段循环查 `isPropagatedField`，只处理三类可序列化值，其他字段跳过。`extractPropagated` 拿到 metadata 后，通过类型前缀还原值和常用日志键名，再把它们加回字段列表。这样 `module` 可以每跳临时追加，不必写回原始消息。

### 字段怎样在日志对象里共存

日志上下文的职责只到“随调用一起交付给记录器”。落到一条日志时，调用位置的局部业务字段与随调用带来的字段并存：比如子任务日志会追加具体工作节点和段列表，而定位调用链的字段不需要出现在每条记录构造处。观察记录的人可以用一个字段筛出调用，再把同次调用里不同节点、不同段的条目排在一起。反过来，只拿公共字段筛选未必能把某条检索唯一对应到一条写入；两者不是相同粒度的身份。

普通字符串字段若按日志工具约定直接化用，就会只有当前进程能读；有传播标记的值才进入下一站所需的传输信封。函数内新建上下文不会使正在记录旧上下文的 goroutine 自动更新；后续日志若直接用旧变量，内容仍来自旧变量，不会凭最新全局状态自动补齐。这个简单规则解释了为什么同一个请求里也可能同时出现带追踪标识和不带追踪标识的记录。

### `_tc` 如何随消息成形

`message.go` 把消息分为可变的 `MutableMessage`、不可变的 `ImmutableMessage` 和事务消息。它们的 `BasicMessage` 有 `Properties`、`IntoMessageProto`，可变消息在提交给 WAL 前还能改属性；不可变消息进入消费端后只读地读回头信息。`messageImpl.injectTraceContext` 与 `overwriteTraceContext` 都写自身的 `properties`，前者在键已存在时不动，后者替换；`immutableMessageImpl` 的覆盖路径也会写属性。因此这里是“消费时重挂下游父 span”的显式覆盖，不是数据负载的不可变承诺。

`NextEventReader` 读的是事件流；`IntoMessageProto` 转换的是带 payload 与 metadata 的日志消息。binlog 的 `magicNumber`、descriptor 和 `FieldID` 表明它有自己的文件结构。本篇没有在 binlog 写入格式里找到从 `_tc` 直接写到行的字段，也没有在 `BinlogReader` 的返回对象里找到 TraceID。持久化日志的消息属性和对象存储中一列的编码元数据，不是同一个结构。即使为 WAL 消息打上了一层追踪，文件读到某个事件也只能证明从哪个数据对象读出了什么，不能仅凭事件类型把这个对象再追溯到某次请求。

### 日志字段和消息身份相互补充

`marshalSpecializedHeader` 处理插入消息日志时，取出 `collectionID`、`segmentIDs`、`rows`，可一次看到一条消息涉及哪些段和多少行；`immutableMessageImpl.MarshalLogObject` 另外加 `messageID`、`lastConfirmed`、`vchannel`、`timetick`，有事务或广播头也会展开。它没有把 `_tc` 整体展开为普通日志字段。因而 `mlog` 的调用链 ID、WAL 的 `messageID` 和日志里的 `segmentIDs` 是不同查询键，排障应先从可靠键收窄范围，再看该调用是否提供了一个共享 span。

<figure class="wiki-viz" data-viz="milvus-trace-lookup-fallback" data-kind="flow-chart" data-title="孤立错误记录怎样挑下一条线索"></figure>

## 怎么实现的

### 字段累积不解绑原有值

`WithFields(nil, ...)` 会把 nil 换成后台 Context；空字段列表直接返回入参，不额外建造一层值。若有字段，`withFields` 从 `getLogContext` 拿旧 `logContext`，构造长度恰好的新切片并追加内容，再以 `context.WithValue(ctx, fieldsKey, ...)` 派生子上下文。`fieldsKey` 是未导出结构类型，避免普通字符串键冲突；旧上下文不变，子上下文可独立增加字段。字段结构支持有序重复键，测试专门区分了普通字段与可传播字段，因此用 map 思路推断“后一次 `WithFields` 一定覆盖前一次 `FieldsFromContext`”是不对的。

日志实例附带惰性应用，受 `logContext.logger` 缓存影响；新增字段不会回头改写一个已绑定旧属性的 logger。出站 RPC 走同一套值的序列化形状，而 `GetPropagated` 与 `injectPropagated` 都按条件扫描。前者返回字符串 map，后者保留 int64/uint64 的类型前缀，两者用途不同。排出线上同名的 traceID 与 logs 中大小写差，先检查 Go 侧键为何已被恢复为 camelCase，再判断网关或日志后端规则。

### gRPC 的拦截器只做搬运

`UnaryClientInterceptor` 在调用前调 `injectPropagated`，随后把扩张后的 Context 交回 gRPC invoker；Stream 客户端则用自己的拦截器在 streamer 前处理。`UnaryServerInterceptor` 一般取 metadata、解析字段，并调用 handler；流服务不是重复 Unary 路径，而是构造 `wrappedStream`，让 `Context()` 返回追加提取字段的那个 ctx。客户端没有字段时不生成空键串，提取端解码多类整数失败则忽略该项，且旧版没有类型标签的 metadata 按字符串解释。这些都是请求链上的传播路径，不能用来证明消息消费端的处理线程必然挂有相同 span。

`internal/util/grpcclient` 在客户端 chain 里接上 `mlog`，这使同一请求内的 RPC 能看到可携带字段。服务端模块名字由模块自己传入，调用者没有字段也能收到 `module`。`pkg/mlog/interceptor.go` 通过 `metadata` 传递，不引入数据文件里的 DDL 字段类型或对象存储路径。实际支持的是列出的三种标量，其他日志类型，如任意 slice、protobuf 对象或出错时的 error，不能靠标记自己获得跨跳传播。

### WAL 写入：不是只有生产端一个盖章点

`produceGrpcClient.SendProduceMessage` 在发 `ProduceMessageRequest` 前调用 `OverwriteTraceContext(ctx, msg)`，因此调用者传入的当前 span 可以写到消息元数据。接收方 `ProduceServer` 还会从随消息返回的上下文提取。并非每次重试就都新建一个相同 ID：它总是从头中取当前 span 的 TraceID 和 SpanID，下游 `StartSpanForMessage` 若成功产生子 span，旧的 SpanID 就会被替换；包裹是否启动 span、是否得到有效上下文，决定后续链路断到哪里。header 更新发生在原型序列化之前，否则改了内存对象、线上请求也看不出来。由此，一次写入携带的标识是一条有来源的因果记录，而并非可以随意重新编号的批次标签。

`walAdaptorImpl.appendOne` 是另一个重要边界：它在实际写 WAL 前启动 `wal.appendimpl` span（未经录制时可能只是 noop），再 `OverwriteTraceContext`，调用底层 `Append`，失败时执行 `RecordError` 和 `SetStatus`，最后 `defer span.End()`。这表示 WAL 实现里的那次真正写入有专用 span；`appendOne` 的注释专门说明涵盖 autowalimpls 的内部重试。若只看生产端或查询端的 ID，把 `appendOne` 称为“唯一的 WAL 里一个 ID 写进去”会遗漏覆盖过程。应把观测追加与业务提交的 span 分开叙述。

### 启动 span 时同时决定遥测内容

`tracerName` 是 `milvus.streaming.wal`。`StartSpanForMessage` 用 OTel Tracer 启动指定名称，只有 `IsRecording` 为真才调用 `buildMessageSpanAttributes`。固定属性包括消息类型、`getVChannel` 所得渠道、是否复制消息；消息有 `_tt` 时填 Int64 的 `message.timetick`，有事务上下文则填 `txn.id`，广播头填 `broadcast.id` 和 `broadcast.vchannels`。普通字符串 `message.vchannel` 是“存在就填”，与 trace 传播头分开保存。span 名称常量覆盖 WAL 追加、分布式追加、捕获追赶消费、分布式消费和次级复制等，不能靠未改过的 trace ID 去替代这些 span 和耗时。记录是否实际送到后端、在界面上能看到哪些属性，又是下一层观测配置决定的事。
### 消费端：提取一次，继续传播另有职责

`consumerImpl` 收 `ConsumeResponse` 时重新 `NewImmutableMesasge`，把 ID、payload 和 properties 交回；它随即用原始消费 ctx 和这条消息执行 `ExtractTraceContext`。非事务走 `startDistConsumeSpanForMessage`：启动 `wal.dist_consume`，把新 span 的上下文 `OverwriteTraceContext` 回消息，并结束这个观测 span，再把恢复后的 Context 作为 `HandleParam.Ctx` 交给处理器。这意味着恢复的是父关系，不代表消费线程的工作全部包在这个很短的 span 里。处理器的业务写入、索引更新需在没有追踪的 processor 里不产生新 span，不能从消费 span 已结束就推断底下没执行。

事务则分多次装配：Begin 的消息进入 `txnBuilder`，中间项累积，Commit 到来后构造成完整 txn 消息。`handleTxnMessage` 在组装完成时启动消费 span，`overwriteTxnMessagesTraceContext` 把 Context 分别覆盖到 Begin、各个 range 内的消息和 Commit。这里不同于 `InjectTraceContext` 的“已有就跳过”，调用处有意选定事务完成时的当前上下文，让这批消息对应同一个下游活动。若构造失败、没有相关处理器或时刻未到，则不能假设每条消息已经完成覆盖。完成后的处理仍接同一 handleMessage 路径，追踪不改变事务提交和可见性的判定。

### 入口不变式与末端边界

`InjectTraceContext` 要求调用方独占消息，因为它修改 Properties；`OverwriteTraceContext` 额外要求调用方明确接受已有字段被替换。没有有效 SpanContext 或编码失败时不写入，`_tc` 存在与否本身不是业务状态的标识。消息代理可能重复传递，重放的时间水位仍由原有消息 ID、timetick 和业务版本逻辑裁决，traceID 不替代去重。提取时没有任何补救“生成新 traceID”的分支，所以没有整链的路由不能靠这个函数凭空补上。

### 后续任务与具体查询的接合处

`shardDelegator.Search` 准备子任务时，日志带 shard 的 collection、channel 等标签，经 `organizeSubTask` 按工作节点和段拆出任务；`executeSubTasks` 在客户端发起执行并接收结果。`searchSegmentsWithRetry` 收到可重试的 publish-gate 错误时，在同一个传入 ctx 上打 `retryCount` 的 Debug；没有从段 ID 反查最初写入 span 的步骤。因此同一次搜索调用，若客户端与查询节点确已建立跨进程的 OTel context，才能在后端按 trace 合并；只凭“找到了段”或“返回了一段结果”不够。

整理同样不是片中每个结果自动带原输入 trace。`mixCompactor` 记录的是待执行的 `compact` 任务，在开始和结束处携带 planID、channel、rows 等；输入数据用读取器与归并过程处理，binlog reader 解密分支自己的调用者建日志时加入 collectionID、fieldID 等，同时也存在 `context.TODO()` 的调用点。压缩改变了数据在段和文件中的归属，无任何保证会保留每一行的原写入记录。这一点是排查误用链路号最可能踩到的位置。`compact` 日志中的字段是任务维度，插入的 traceID 是请求维度，只能通过渠道和计划构建关系，在相关输入确实对应时才进一步确认行。

## 一次操作里数据怎么变

以下是一次插入和随后检索，带编号的是源码参与角色；示例值仅用于解释。

1. 客户端或 Proxy 的请求先有一个可录制 span，例如 `traceID=T1`、`spanID=S1`。如果它用 `mlog.WithFields(ctx, mlog.String("trace_id", "T1"))` 只是普通字符串字段，出站时必须 `OptPropagated()` 或显式创建可传播字段，否则跨 gRPC 的日志不会自动保留它。此处 traceID 与日志键的拼写并不意味着自动生成 OTel span。
2. Streaming 的发送端 `SendProduceMessage` 用当前 ctx 覆盖 `_tc` 为 `(T1,S1,Flags)`。服务端 WAL 适配器在实际写之前 `StartSpanForMessage`，若启用了有效录制器且产生 `S2`，新的 `wal.appendimpl` span 有父 `S1`、同 `T1`，则 `_tc` 改成 `(T1,S2)`。原头被应用层覆盖，不是两个头并存。随后进入下层 `Append`；重试仍在这段 span 下执行，误差会加到其遥测状态中。
3. WAL 消息被消费，`ExtractTraceContext` 从 `_tc` 恢复远程父 span；事务要等 `Build(commitMsg)` 成功才组合，随后覆盖 Begin、子项、Commit。`startDistConsumeSpanForMessage` 产生未录制时可能是 noop 的 `wal.dist_consume`；能录制则子 span 的 ID 与 Ticket 不同，写回元数据。这点说明“全链日志都有 T1”是调用关系成立时的描述，不是每行业务日志自动产生 T1 的机制。
4. 插入被缓冲、封块和写出时，消息的 `_tc` 是否存在不进入阈值或行数计算。`ShouldFlush` 决定何时把缓冲交给写入器；它并没有根据 `_tc` 去分批。binlog 的 manifest、事件与字段文件均按自身的存储格式读写。λ 段或新 binlog 可以没有该字段；排障阶段先要找的是包含该数据行的段、vchannel、时间和文件路径，而不是期待文件里还有 WAL 头。
5. 整理时新的计划分配或复用段，`mixCompactor` 读输入并产出输出。它记录 `planID`、输入总量及输出相关字段；没有一个从 `_tc` 读入再写入输出文件的步骤。在这个阶段能稳定掌握的是拓扑变化，例如某个 insert 消息的 segmentID 可在压缩后不再直接作为最终段的标识。原 `T1` 只在遥测后端如有额外传播时才可能继续存在，不能当成输出的继承属性。
6. 查询启动另一个请求，Proxy 与查询节点产生自己的调用上下文。`Search` 的 `waitTSafe`、段规划、`searchSegmentsAttempt` 或 `executeSubTasks` 若发现错误，可见的日志字段包含段列表、节点、taskType；它们的本机 span 和调用者是否同 T1 取决于 RPC 端到端上下文，与写入时的 `_tc` 没有合并动作。即使搜索就读到刚写的段，也没有根据同一 span 给返回向量盖章。最终更可靠的排查链是时间窗内记录到的对象和段迁移，与两端遥测在重叠时段相互印证。

## 关键取舍

**传播独立于业务正确性。** 用附加属性而非必需头，接收端可对坏头选择保持原 ctx。好处是旧消息、第三方消息、关闭遥测不拖垮写入；代价是“存在 traceID”不证明全部节点都有这份信息，只能说明至少某一个上下文阶段有有效 span。

**先到者保留，下游覆盖由调用方承担。** `InjectTraceContext` 不覆写已存在 `_tc`，`OverwriteTraceContext` 则有意替换，适合在 WAL 真正追加、消费开始等边界选当前活动。缺点是属性是可变地图，同一消息的不同覆盖点读到的 header 并不相同；调用者必须理解上下文冻结和重试，才能避免把两个不同 span 的 ID 串成错误的因果链。

**日志字段与消息身份各安其位。** 所有东西塞进 metadata 会冗长且泛化，而无类型字符串靠约定；保留 OTel 三字段更紧凑，另用 `messageID`、`segmentID` 还原数据关系。这使各层各自可调试，但也意味着不能用一个关键词就自动找到全部证据。

**默认不隐身传透。** 普通字段不传播，计时 span 不依消息属性自动跨段，打开录制与否影响你看到的内容。让观测更准确需要预先明确传播格式，而不是在服务端凭名称猜一个父子关系。这个局部最少规则的代价，是多跳诊断要在边界逐点验证注入与提取。

## 边界与常见误解

- **清单所称“每批数据带链路标识贯穿压缩和查询”过强。** 当前 WAL `_tc` 是有效的 OTel SpanContext 子集，主要沿 WAL 消息生产、分发消费与复制传播；源码没有以 TraceID 识别稳定数据行，也未见压缩器和查询读取 `_tc` 并据此输出相同链路 ID 的机制。日志中能关联的上游上下文与自动血缘不是同一个概念。
- **清单里的“有标识精确到段，无标识走时间窗”不是代码的降级算法。** 代码是存在有效 span 就存、没有或损坏则返回原 ctx；没有规定按缺关键数据段退化为时间窗查询。实际排障应先拿渠道、段 ID、messageID、时间范围收窄；轨迹的缺失只减少可证实的父链。
- **`traceID` 不等于 WAL `messageID`。** TraceID 识别一个调用链，messageID 识别 WAL 一条消息；同次插入拆分多条消息后，只查其中一个 ID 可能只见部分子链。`segmentIDs` 也只是入日志的定位字段，不足以唯一标识一行。
- **`_tc` 不含自定义日志属性。** Baggage 和 `mlog` 的日志字段不是该字段的一部分；有 `TraceID` 不代表服务器已有原始查询向量、某段内部索引游标或 C++ 侧每条日志的线程上下文。
- **时序纠偏。** 提取与启动 span 在消费开始、after txn build、实际 WAL 追加等不同阶段发生；仍按一进入组件就假定所有动作自动继承 T1，会误判。对于 `TimeTick`、`nil`、没有有效 SpanContext 或编码失败，函数明确不写。

## 源码落点

| 文件 | 符号 | 作用 |
|---|---|---|
| `pkg/mlog/context.go` | `logContext`、`WithFields`、`withFields`、`GetPropagated` | 可复制、按插入顺序累积的上下文字段 |
| `pkg/mlog/field_enum.go` | `OptPropagated`、`FieldTraceID`、`FieldSpanID`、`restoreWellKnownLogKey` | 字段构造、显式传播标记、已知键名还原 |
| `pkg/mlog/interceptor.go` | `UnaryServerInterceptor`、`StreamServerInterceptor`、`injectPropagated`、`extractPropagated` | gRPC 四种调用的 metadata 侧 |
| `pkg/streaming/util/message/trace.go` | `StartSpanForMessage`、`InjectTraceContext`、`OverwriteTraceContext`、`ExtractTraceContext` | `_tc` 的编解码、有效性和 span 属性 |
| `pkg/streaming/util/message/properties.go` | `RProperties`、`messageTraceContext` | 只读属性接口和保留键 `_tc` |
| `internal/streamingnode/server/wal/adaptor/wal_adaptor.go` | `appendOne` | 覆盖 header、重试与外层追加 span |
| `internal/streamingnode/client/handler/consumer/consumer_impl.go` | `startDistConsumeSpanForMessage`、`overwriteTxnMessagesTraceContext` | 分发消费期间的父关系与事务覆盖 |
| `internal/streamingnode/client/handler/producer/produce_grpc_client.go` | `SendProduceMessage` | 发送前覆盖当前上下文 |
| `internal/querynodev2/segments/search.go`、`internal/datanode/compactor/mix_compactor.go` | `searchSegmentsWithRetry`、`compact` | 按上下文或集中任务记录的检索/整理场景边界 |
| `internal/querynodev2/pipeline/insert_node.go` | `insertNode`、`addInsertData` | 取消息恢复的 `TraceCtx` 记插入准备阶段日志 |

## 参考

- [Milvus 源码：消息追踪上下文与属性](https://github.com/milvus-io/milvus/blob/master/pkg/streaming/util/message/trace.go)
- [Milvus 源码：WAL 追加适配器](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/adaptor/wal_adaptor.go)
- [Milvus 源码：日志上下文](https://github.com/milvus-io/milvus/blob/master/pkg/mlog/context.go)
- [Milvus 源码：gRPC 衔接](https://github.com/milvus-io/milvus/blob/master/pkg/mlog/interceptor.go)

## 与主核 / AI 的关系

对主核最可迁移的是“沿调用传播观测，沿数据保留身份”的分工。主核检索或写入若要给每一批数据一个可追溯标记，应明确它是入参业务号、结果批次还是日志所属 span；不能借用可能被重写的追踪父 ID 当去重键。F93 收束到这点：故障定位需要同时看业务对象和调用链，少一边时补另一边，不把弱关联误当稳定承诺。
