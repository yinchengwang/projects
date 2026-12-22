---
project: milvus
feature: dml-wire-dispatch-and-delete-visibility
title: 插入、删除与 Upsert：线格式、分派和那条删除轨迹
page_type: feature
schema_version: 2
refs:
  - path: pkg/mq/msgstream/msg.go
    symbols: [TsMsg, BaseMsg, InsertMsg, DeleteMsg, UpsertMsg, TimeTickMsg, Marshal, Unmarshal, CheckAligned]
  - path: pkg/mq/msgstream/unmarshal.go
    symbols: [UnmarshalDispatcher, ProtoUnmarshalDispatcher, ProtoUDFactory, NewUnmarshalDispatcher]
  - path: pkg/mq/common/message.go
    symbols: [GetMsgType, GetMsgTypeFromRaw, MsgTypeKey]
  - path: pkg/streaming/util/message/message_type.go
    symbols: [MessageType, MessageTypeTimeTick, MessageTypeInsert, MessageTypeDelete, MessageTypeTxn, MessageTypeFlush, MessageTypeCreateSegment]
  - path: pkg/streaming/util/message/properties.go
    symbols: [CheckIfMessageFromStreaming, messageVersion, messageTypeKey]
  - path: pkg/streaming/util/message/message_impl.go
    symbols: [messageImpl, MessageTypeWithVersion, Payload, decodePayload, Properties]
  - path: pkg/streaming/util/message/reflect_info.go
    symbols: [NewInsertMessageBuilderV1, NewDeleteMessageBuilderV1, NewTimeTickMessageBuilderV1, MutableInsertMessageV1, ImmutableDeleteMessageV1]
  - path: pkg/streaming/util/message/specialized_message.go
    symbols: [SpecializedImmutableMessage, Header, Body, MustBody, decodeProtoB]
  - path: pkg/proto/messagespb/messages.pb.go
    symbols: [InsertMessageHeader, DeleteMessageHeader, TimeTickMessageHeader, PartitionSegmentAssignment, SegmentAssignment]
  - path: internal/proxy/dml/task_upsert_streaming.go
    symbols: [UpsertTask, appendUpsertAttempt, packInsertMessage, packDeleteMessage]
  - path: internal/proxy/dml/task_insert_streaming.go
    symbols: [repackInsertDataForStreamingService]
  - path: internal/proxy/dml/task_delete.go
    symbols: [repackDeleteMsgByHash]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go
    symbols: [dispatchMessage, applyInsertMessage, applyLiveDeleteMessage, applyDeleteRequest]
  - path: internal/streamingnode/server/wal/vchannel/growingruntime/segment.go
    symbols: [applyDelete, deleteTimestampsFromRequest, insertTimestampsFromRequest]
---

# 插入、删除与 Upsert：线格式、分派和那条删除轨迹

## 先讲个场景

客户端发来一次删除，日志里不应多出一个新向量；发来一次 upsert，也不能把旧版本和新字段作为同一件事就原地覆盖。假设要撤回向量 k 的旧版本再加一份新向量。后端按消息类型识别操作，让插入的体提供字段，让删除的体提供旧主键和时间；查询通过版本比较决定哪份留下。本文从共享定义讲到实际的消费路径，解释为什么一次直观的更新会被拆成不同的记录，以及为什么所谓删除并没有当场抹去字节。可以先把三类消息想成三种包裹：到仓库要收货，寄一张停用某旧货号的指令，再盖一个统一时间邮戳。包裹上写着类型，第一眼就知道去收货台还是去管理台；里面的清单只在需要时展开。若把这几张纸混塞进一个笔迹模糊的单子，处理单元得猜里面是数据还是撤销，把旧货号错当新向量去存储，后果会比多发一封信更严重。

## 一句话职责

消息外壳负责声明类型、定位集合与通道，并配套相应的队列属性；类型化体才承载数据、主键与时间等信息。代码根据消息类型选择解释方式，有时把一次 upsert 展开成插入与删除，而下游把删除当成带时间戳的可见性约束。

## 机制是什么

### 共享定义不等于共享同一种载荷

老接口 `pkg/mq/msgstream/msg.go` 中，`InsertMsg`、`DeleteMsg` 和 `TimeTickMsg` 都把 `BaseMsg` 嵌在外围，再嵌特定 protobuf 请求。它们通过 `TsMsg` 暴露同样的 `Type()`、ID、VChannel 与时间等方法，体则由各自结构承担。`InsertMsg` 有集合和分区等业务定位，以及行式 `RowData` 或列式 `FieldsData`；`DeleteMsg` 有主键与时间戳，时间刻度消息只用自身的声明对象。接口共享的是可被分类和运送的外形，绝非一份可以随意换类型的统一字段表。

### 消费分类在源与体之间

传统路径的发送侧把 `MsgType` 放进 `Properties`，接收时 `common.GetMsgType` 优先从 `msg_type` 属性读类型；属性没有有效类型时尝试在 payload 开头解码消息头来取得。`ProtoUnmarshalDispatcher` 把类型值映射到 `InsertMsg.Unmarshal`、`DeleteMsg.Unmarshal` 等函数，这解释了为什么调用者应先读类型，再用相匹配的函数处理主体。新版流式信封使用 `_t` 属性，并用 `_v` 版本属性区分消息格式；消息构造器让类型相应的专用头与正文各归其位。

### 当前写入路径的两种专用记录

代理的 `UpsertTask` 有两个打包动作。`packInsertMessage` 可以借 `repackInsertDataForStreamingService` 分配目的段并生成插入类消息，`packDeleteMessage` 在符合条件的旧主键集合上通过 `repackDeleteMsgByHash` 准备删除。`appendUpsertAttempt` 把 `insertMsgs` 与 `deleteMsgs` 拼接后交给 `streaming.WAL().AppendMessages`。追加结果返回最大 tick，但这里不把它表述成一个不存在的“Upsert 请求在队列里原样解码”。

这两个记录带有不同的专用头。`messagespb.InsertMessageHeader` 含有 `CollectionId`、`Partitions`、可选的 `SchemaVersion` 等；分区项再指向 `SegmentAssignment`。`DeleteMessageHeader` 含集合和行数，而真正待删除的主键在删除请求体中。`TimeTickMessageHeader` 不包含这份业务行表；时间边界来自记录本身，消费者不必先解出所有业务字段才能按类型分派。

## 数据结构长什么样

下表明确区分专用头与请求体中的字段，没有按 protobuf 标签号码画缓冲区。不同头格式表达不同操作的信息需求：插入须知道写哪些段与哪些字段，删除须知道删哪些旧身份，时间刻度须表达一道边界。`Message` 的属性位与专用头是分别编码的区域。

三类头不能直接拿同一种固定偏移量去读一个表示集合的整数，再当成同一份行清单。编码工具存的是一份文件，应用读的是映射到具体头与体的结果：集合属于外层共同信息时仍可在专用结构中重复一份供该类处理者使用，而只有插入才有的分区与段归属留在插入头。`DeleteMessageHeader.Rows` 是记录行数提示，与 `InsertMessageHeader.Partitions` 里多层对象不同，不能用相同字段名都出现就假设它们存放同一种信息。具体到一个主键，还需到 `DeleteRequest.PrimaryKeys` 中去取；正文里的时间列表与信封时间也是两个读法。

| 层次 | 插入记录 | 删除记录 | 时间刻度记录 |
|---|---|---|---|
| 标记与定位 | 类型 `MessageTypeInsert`；`_t` 标类型，`_v` 标流消息版本，`_vc` 可限虚拟通道 | 类型 `MessageTypeDelete`；使用同一版本属性规则 | 类型 `MessageTypeTimeTick`，由流系统自行控制 |
| 专用头 | 集合、分区/段分配、可选 `SchemaVersion`、幂等结果等 | 集合与 `Rows` | `TimeTickMessageHeader` 自身无此组行级业务字段 |
| 正文对象 | `InsertRequest` 的行或列字段、ID、逐行 timestamps 等 | `DeleteRequest` 的主键、timestamps、分区等 | `TimeTickMsg`；外围信封的时间刻度，不是数据行 |

在经典接口，`InsertMsg.Unmarshal` 看 `Timestamps`：开头第一项先作起止值，再遍历取最小、最大，填充 `BeginTimestamp` 与 `EndTimestamp`。`DeleteMsg.Unmarshal` 同样在非空时间戳上做范围初始化与扩取，并把旧式 `Int64PrimaryKeys` 在缺新 `PrimaryKeys` 时补成 `IDs`，同时设 `NumRows`。`DeleteMsg.CheckAligned` 检验主键数、行数与时间戳数一致。两类请求都可能有多条记录属性，不能只取这条信封的一个时间戳去代表每行。

新版构造器把头与体分型：`NewInsertMessageBuilderV1` 使用 `InsertMessageHeader`、`InsertRequest`，`NewDeleteMessageBuilderV1` 使用 `DeleteMessageHeader`、`DeleteRequest`。`Header()` 不是正文对象；通过专用 `MustBody` 或会返回错误的 `Body` 得出体。信封的 `MessageTypeWithVersion` 还保存类型与线格式版本，`_v` 属性与构造路径共同决定解析接口。新版 `messageImpl` 的解码取正文前会检查加密头并可能解密，因此记录保留的字节与消费者得到的明文字节不可一概等同。

## 怎么实现的

### 写入格式：体是 protobuf，强类型外壳负责选择解释函数

传统 `InsertMsg.Marshal` 调 `proto.Marshal(insertRequest)`，`DeleteMsg.Marshal` 调 `proto.Marshal(deleteRequest)`；两类 `Unmarshal` 先转为字节或沿用原始字节，再解成对应请求对象。若具体消息没处理对，类型断言失败也会成为这条线格式契约的一部分。不要把 Go 字体符或结构体字段序本身视为线格式。行式插入由 `RowData` 的条数定义 `NRows`，列式读 `NumRows`；列式检查时对各字段求实际行数，并逐项与通配行数一致，此外还要检查 `RowIDs`、时间戳和行数对齐。

`GetPorperties` 把 `ChannelTypeKey`、`MsgTypeKey`、`MsgIdTypeKey`、`CollectionIDTypeKey` 和基类的原始 timestamp 放进字符串属性表，然后发送侧另加追踪上下文。属性里的类型名用于分派，属性中原集合 ID 供包装器读取业务边界；`DeleteMsg.CollID` 等返回请求字段。内部的解析器对缺失或无效的类型会处理不一致，不应用任意的“未知类型先当插入”弥补错误记录。若拿不到可识别的类型，就无法知道该调用哪张解码表。

### 构造新版消息：头供定位，体供业务处理

`UpsertTask.packDeleteMessage` 对空的主键名单返回无删除消息，如果调用者没提供删除子集才退回 `ut.oldIDs`；这意味着有其他合法写入路径可能不需要显式删除。非空时，代理按 hash 生成可以进入不同 vchannel 的删除后，用 `NewDeleteMessageBuilderV1` 把头设为 `DeleteMessageHeader{CollectionId: ..., Rows: ...}`，体用对应 `DeleteRequest`，并写 vchannel 与加密配置。头里的 `Rows` 与请求中的主键数不能因为命名接近就跳过一致性核对；分区段归属更不是仅凭一个集合名就能推出的。

插入的旧候选在代理端复用插入重打包逻辑，因此使用了段分配、vchannel、schema 版本等信息。`InsertMessageHeader` 中的 `SchemaVersion` 是可选字段，注释表明缺省和明确值有不同含义，所以消费者不能把零值默认为“当前必是最新版本”。`IdempotentResult` 也挂在该头，其注释明确幂等键本身在 `_ik` 属性，统一读取无须解码整张头。消息分派后仍要按类型解对应体，布局不同不等于每层都必须全部解码。

### 选路前的数据：插入先分拨，删除先做主键选择

在当前 `UpsertTask`，插入打包用 `ut.schemaVersion`、选出的 `channelNames` 及分区键与 CAS 配置，让每条记录的段和通道隶属于正确的 schema 与分配。删除的 `repackDeleteMsgByHash` 使用 `ut.BeginTs()` 与集合分区信息，和插入数据所处的上下文分别封装；新向量与旧对象的行字段不共享请求体。结果按 hash 分成合法批次。随后两部分在代理合并成发送输入，而不是等到接收端看到两套体才知道这是业务 upsert。

### 为什么不能写成一种线格式再靠体中的规则猜

消息头决定找集合、哪几段和是否存在版本约束，消息体决定哪些数据或主键。如果消费者先试图按插入解，一条删除记录的主体并不携带整套新向量；若先按删除解，一条插入记录的体也不能凭空给被覆盖旧行造出主键。分区、schema、幂等结果在目前的结构中各自有归属。不同段还可能有不同 schema，单看某条日志常不足以决定当前全部字段的呈现，所以这些信息分处不同层。

### 接收 DML 的入口让类型真正决定动作

当前图景不止是 `pkg/mq/msgstream` 的旧分发器。查看 `internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go`，`dispatchMessage` 接一个不可变的流记录，根据 `msg.MessageType()` 选择。`MessageTypeInsert` 且允许应用增长段时进入 `applyInsertMessage`；它把记录中的段分配取出，找到属于当前运行时的增长段，再走 `segment.applyInsert`。`MessageTypeDelete` 只当允许应用 transform 时进入 `applyLiveDeleteMessage`：删除用 `DeleteMessageV1` 的体，配上 `msg.TimeTick()`，交 `applyDeleteRequest`。

`MessageTypeTxn` 则同时有更细的路径：增长段部分可以应用插入，transform 部分可以应用内层删除；它不因为标为事务就省略类型遍历。`MessageTypeFlush` 与 `MessageTypeCreateSegment` 是管理运行时视图的动作，会按各自分支处理段标记和归属，但本页不把它们当成数据写操作。未知类型落到 default 并返回 nil，这来自“本运行时不负责该分支”的局部写法，不代表系统把未知消息确认后丢弃的承诺。

### 从删除体走到旧版本的抑制，不写覆原始字节

`applyDeleteRequest` 取请求的 `PartitionID` 与 `PrimaryKeys`，通过 `ParseIDs2PrimaryKeysBatch` 还原为可比较的主键；时间用 `deleteTimestampsFromRequest(timeTick, request)`。这个函数在当前实现将一个 tick 重复到主键个数，而 `insertTimestampsFromRequest` 会从请求的 `NumRows`、`RowIDs` 或 `Timestamps` 尝试推导行数。二者都不应一概说成“只用请求中的时间列表”：当前删除路径明确传入信封 tick，旧的 `DeleteMsg.Unmarshal` 则还恢复自身请求起止字段。

每个入选主键因此只获得一份带删除时间的信息，进入 `deleteFromSegments`，对可命中旧版本的段应用删除。删除记录表达的是某种版本被其后的时间刻度隐藏，不是在此处给整个历史段逐个擦字节，也不要求新插入落入同一个段号。分段分派可发生在前，如果旧版本落在已封段、L0 或其他运行时，删除的影响需要相关结构一起解释；本页画的是局部路径，下游还要按段状态处理。

### 一次 upsert 的局部解析：先有逻辑意图，后有外壳

API 的 `UpsertTask` 不必然接收调用者提供的一对现成记录。执行时先在 `prepareUpsert` 等步骤生成旧候选与新行，再分配段、切分 vchannel、填头字段。`packDeleteMessage` 对空集合直接返回 nil；分段后每条删除的 `Rows` 不等于原来总请求规模，它表示被入选的那份数据。`messages := append(insertMsgs, deleteMsgs...)` 只保证参数输入有这两种排列，不能自动证明全部标记成一个底层事务对象。`AppendMessages` 返回后，还要看结果错误和取到的响应，未得到成功答复不应当作“两种都已生效”。

### 如何按线格式版本读取

`Header()` 与 `Body()` 是专用的读取；`NewInsertMessageBuilderV1` 和 `NewDeleteMessageBuilderV1` 明确指向第一版格式的构造入口。版本说明位于 `MessageTypeWithVersion` 和消息属性，不能只看 protobuf 的 MessageType 枚举。旧类中的对象可以通过 `GetTsMsgFromConsumerMsg` 和 dispatcher 区分，当前不可变消息经 `MustAsImmutableDeleteMessageV1` 等类型化访问。两套机制接受不同的接口并有不同验证时机，迁移时不能两个都假定已经填写。

### 属性的可观测性不是业务提交状态

属性存在并不意味着所有接收者已经处理。幂等键服务于重试判定，它和写入请求 ID 的字段含义不同。删除可见所需的 tick 与一条记录返回的 timestamp、消费者继续位置也没有替代关系。分派器找到结构、段处理者应用变更、查询使用已经进展的版本是三种里程碑。某个记录的属性可读并不意味着下游结构已完成调整。

## 一次操作里数据怎么变

先看新记录：假设一次普通插入产生一个专用头与完整 `InsertRequest`，分配已指定某个目的段。分派器通过插入分支找到段并应用；如果它是 upsert 的组成部分，它和删除可以分别产生记录，一个请求体无法提供旧主键的数据不能因此变成旧记录本身。

以删除主键集合 [k1,k2] 为例。客户端意图只来自一个删除请求；在当前代理打包时，hash 决定 k1、k2 各去哪一 channel 和段。同一个请求可能产生两个只有部分请求内容的新外壳，分别有删除类头、对应主键、时间和集合定位，各自放到发送输入。这里所谓的拆开关联是路由给各分片，不是将旧值“改成 null”。如果两个主键归同桶，它们可留在同一请求体中，但接收端解释的仍可能是逐主键逐时间。

接收端先读 `msg.MessageType()`，看到删除就走 `applyLiveDeleteMessage`，在该分支中用 `MustAsImmutableDeleteMessageV1` 取 `DeleteRequest`。`dispatchMessage` 按消息类型只进入对应动作，到 `applyDeleteRequest` 才抽分区与主键，给各键配对本次 `timeTick`，交删除段处理逻辑。把这些对象相互核对：同一删除原请求跨分桶形成不同体，每个体有自己的主键集合，不能将单个体看成所有原行同时被减小；于是 `DeleteMessageHeader.Rows` 要随对应子请求而非总请求解释。新插入进入自己的分配路径时，段号和 schema 也以对应记录为准；旧行怎样受影响由删除的时间决定。应用后查询能查到什么，依旧取决于版本与时间边界。下文跟踪一条删除时，问每一步得到的是主键集合、时间、段的位置，还是一条已经可查询的数据。

如果两个主键的 hash 落入同一个桶，它们可以留在同一删除请求里，各自主键与时间仍由下游列表逐项对待；跨桶时则没有一份统一的行列表贯穿整个路径。这个差别既出现在代理构造外壳时，也出现在接收者核对头中占位数量与体内数据时。把两种情形都画成把一个整数行数改小，就漏掉了分桶重打包与小批尺寸的关系。

## 关键取舍

按类型分派，让多种业务字段能共用一条日志，也使不同的校验时机清晰：删除可以只撞分区、主键与版本，插入还要检查字段的 schema 对齐。代价是新消息格式必须同时进化访问公开类型与解包使用的头、体和版本，不把这些都揉在开放对象中随意加字段。

把 upsert 拆成插入和删除，可复用分配段、按主键分组以及版本可见性的既有路径。代价是源码里不保证有独立的单条 upsert 外壳；API 成功时间、队列位置、最终查询时的亮相也分开。局部更新还涉及请求校验与 CAS 类信息，不在本页的普通插入或删除序列中凭空假定“新向量整体替换”。

## 边界与常见误解

- 别把清单字面理解为每种变更都有含 `UpsertMsg` 的线格式。传统定义确有 `UpsertMsg` 组合结构，但当前 `packInsertMessage`／`packDeleteMessage` 和 `AppendMessages` 实际走两个专用构建器。看到 `insertMsgs` 与 `deleteMsgs`，比仅找一个名为“upsert”的枚举更可靠。
- 别把公共类壳看成一整张可直接 decode 的 JSON，也别把时间刻度头认为带着插入数据或删除主键表。它是流位置、分派及时间边界相关对象；当前 `deleteTimestampsFromRequest` 取信封 tick 填充多主键。
- 别把“消息类型和名称已经路由好”理解成类型或体一定可信。代理在构造时有对齐检查与路径约束，旧解码也会做类型、字段数与时间范围验证；未知或版本不匹配的错误需要处理，不能靠任意回退。
- 删除写入不等于回收段内全部字节。后续的查询、压缩和清理读取这些删除信息来完成可见性变化，本页不扩展成完整垃圾回收过程。队列的保留期和恢复范围也决定旧数据会被怎样回放，不能因本页画了一个消费路径就默认跨桶是原子事务。

> 清单纠偏：非排除项，但“三类各有一条独立线格式”的表述太满。当前代理 upsert 可分解为有各自头与体的插入和删除；虽在经典定义中保留 `UpsertMsg` 容器，也不应把它当作下游统一接线。

## 源码落点

经典类别和显式 Marshal／Unmarshal 在 `pkg/mq/msgstream/msg.go` 的 `InsertMsg`、`DeleteMsg`、`TimeTickMsg`、`UpsertMsg`；类型分派查同目录 `unmarshal.go` 的 `ProtoUnmarshalDispatcher`、`ProtoUDFactory` 与 `pkg/mq/common/message.go` 的 `GetMsgType`。新版头体字段与版本在 `pkg/proto/messagespb/messages.pb.go`，构造具体看 `pkg/streaming/util/message/builder.go`、`reflect_info.go` 与 `specialized_message.go`。写入入口查 `internal/proxy/dml/task_upsert_streaming.go`；消费分支查 `internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go`，删除时间转换及段影响继续读同目录 `segment.go`。

## 参考

[经典消息类型与序列化](https://github.com/milvus-io/milvus/blob/master/pkg/mq/msgstream/msg.go)、[新类消息构造工厂](https://github.com/milvus-io/milvus/blob/master/pkg/streaming/util/message/reflect_info.go)、[Upsert 流式执行](https://github.com/milvus-io/milvus/blob/master/internal/proxy/dml/task_upsert_streaming.go)、[增长段消息分派](https://github.com/milvus-io/milvus/blob/master/internal/streamingnode/server/wal/vchannel/growingruntime/dispatch.go)。按本机对应源码核对。

## 与主核 / AI 的关系

向量主核的相似度、字段过滤、段索引是检索工作，不在这里执行。消息类型分派与删除记录影响哪些版本达到主核可检索的边界；模型或应用若要重放业务写入，则须有相应的幂等与版本策略。AI 应用的更新常是更换向量、附加字段或撤回旧内容，在此表现为日志中的变更意图。线格式的存在不表示所有索引已重建，也不表示所涉模型制品已被移除。

<figure class="wiki-viz" data-viz="milvus-dml-envelope-layout" data-kind="struct-layout" data-title="记录信封、类型化头和业务体的位置"></figure>

<figure class="wiki-viz" data-viz="milvus-dml-dispatch-actions" data-kind="matrix-grid" data-title="当前流式消费者的消息类型与动作"></figure>

<figure class="wiki-viz" data-viz="milvus-delete-consumption-trail" data-kind="trace-path" data-title="一条删除请求的主键、时间与可见性轨迹"></figure>
