---
project: milvus
title: MsgStream：成批收发、队列适配与确认边界
feature: msgstream-batch-transfer-dispatch
page_type: feature
schema_version: 2
refs:
  - path: pkg/mq/msgstream/msgstream.go
    symbols: [MsgStream, MsgPack, ConsumeMsgPack, ConsumeMsg, MarshaledMsg, Factory, NewMarshaledMsg, UnmarshalMsg, SimpleMsgDispatcher]
  - path: pkg/mq/msgstream/mq_msgstream.go
    symbols: [mqMsgStream, NewMqMsgStream, AsProducer, AsConsumer, Produce, Broadcast, receiveMsg, Close, MqTtMsgStream, NewMqTtMsgStream]
  - path: pkg/mq/msgstream/repack_func.go
    symbols: [InsertRepackFunc, DeleteRepackFunc, DefaultRepackFunc]
  - path: pkg/mq/msgstream/msg.go
    symbols: [TsMsg, BaseMsg, InsertMsg, DeleteMsg]
  - path: pkg/util/paramtable/service_param.go
    symbols: [MQCfg, ReceiveBufSize, MQBufSize]
  - path: pkg/mq/msgstream/mq_factory.go
    symbols: [PmsFactory, NewMsgStream, NewTtMsgStream]
  - path: pkg/mq/msgstream/common_mq_factory.go
    symbols: [CommonFactory, NewMsgStream, NewTtMsgStream]
  - path: pkg/mq/mqimpl/rocksmq/client/client_impl.go
    symbols: [client, CreateProducer, Subscribe]
  - path: pkg/mq/msgstream/mq_msgstream_test.go
    symbols: [TestMain, getPulsarInputStream, getPulsarOutputStream]
  - path: pkg/mq/msgstream/unmarshal.go
    symbols: [UnmarshalDispatcher, ProtoUnmarshalDispatcher, ProtoUDFactory, NewUnmarshalDispatcher]
---
# MsgStream：先把传输包与业务提交分开

## 先讲个场景

一次写入批次里有两行，分属两个 channel。调用者把逻辑批次交给 `MsgStream`，并像两端都使用队列一样准备发送、接收和设置游标。实际工作先在 `Produce` 里按 hash 重打包，再由每个 channel 的队列生产者发出去。监听同一 topic 的节点拿到 `ConsumeMsgPack`，通过 `ConsumeMsg` 读路由与位置，需要业务字段时再调用 `Unmarshal`。接口把队列适配隐藏起来，但没有把“发送成功”“消费者确认”“写入可查”合成同一个事件。本文按本机源码中的经典批量路径解释，不能外推到所有新版写入路径。

为什么需要这个门面？节点只知道自己该服务哪些分片，却不想因集群从进程内消息队列切成网络消息服务就要改写全部消息解码与分发逻辑。先把写入变成有序的流记录，另一个进程就能用同样的入口主动消费，而不是业务请求线程在内存里同步调用每个数据节点。代价是发送接口会先于用户可查询的视图返回；使用者必须观察持久化和位置，不能只检查客户端调用有没有报错。

## 一句话职责

`MsgStream` 为调用者提供按 channel 配置角色、成批 send、订阅取消息和恢复位置的统一门面，把分桶、序列化和接收缓冲放在流的内部。真正的传输在 `mqwrapper` 适配层。它是一个至少一次传输的工作接口，不承诺跨节点的原子提交。

## 机制是什么

### 一个接口把角色切换放在流对象中

`pkg/mq/msgstream/msgstream.go` 的 `MsgStream` 在同一个接口里放了两组方法。生产侧 `AsProducer` 建端点，`Produce` 按 hash 选择目标，`Broadcast` 向全部已有端点发送，`SetRepackFunc` 替换拆包策略。消费侧 `AsConsumer` 订阅，`Chan` 交出 `ConsumeMsgPack`，`Seek` 按位置追赶，`GetLatestMsgID` 接受 channel 名。接口没有强制生产、消费互斥，同一个 `mqMsgStream` 可持有 `producers` 映射和 `consumers` 映射，由独立锁管理它们。

`TsMsg` 则是被流运送的业务消息类型，具有 ID、类型、起止时间戳、业务边界、hash 键与位置访问和 `Marshal`/`Unmarshal`。`MsgPack` 用 `[]TsMsg` 组成发送批次；`ConsumeMsgPack` 的 `Msgs` 却是 `[]ConsumeMsg`，并不等于在接收处全部已经得到具体 Go 类型。这层差别让接收方能先查类型、队列 ID、时间戳，再决定何时调用业务解码。

### 队列多一层适配，流不必继承厂家客户端的类型

`CommonFactory.NewMsgStream` 先通过 `Newer` 建立 `mqwrapper.Client`，再用 `NewMqMsgStream` 配好 `ReceiveBufSize`、`MQBufSize` 和 dispatcher。`PmsFactory` 为 Pulsar 构造客户端，Kafka 工厂以及 RocksMQ 客户端也可以接入 `mqwrapper` 的 CreateProducer、Subscribe、Close 契约。`EnableCompression` 是创建生产者时的域选项，适配器或客户端决定它的实际传输行为；在适配边界设置开关，不再需要在发送端为每种队列分别重写 hash 与批打包。

### 消费视图有直传与按水位合批两种

`NewMqMsgStream` 构造 `mqMsgStream`，普通接收路径每读到底层一条就产生一个 `ConsumeMsgPack`。`NewMqTtMsgStream` 构造 `MqTtMsgStream`，每个消费者有自己的缓冲和等待循环，等到 tick 后在合并路径交付接近水位范围的包。工厂里的 `NewTtMsgStream` 或按原生 tick 处理的其他调用方不能与表示“在这个流上生产”的 `NewMsgStream` 混为一谈。两者存储随时间戳推进的业务消息并不排斥，但消费批的切法不同。

## 数据结构长什么样

核心存储可拆成三份账：`mqMsgStream` 保存 `producers`、`consumers` 两个映射与对应的有序 channel 名单，映射的值是适配器接口；公共发送字段 `repackFunc` 选桶规则，`unmarshal` 给通用解码处使用；`receiveBuf` 是有界 Go channel，容量是 `receiveBufSize`，而另传给订阅端的 `BufSize` 属于 `MQBufSize`。`bufSize` 名字相同但位置不同，不能当成 send payload 长度或队列水位的阈值。

`BaseMsg` 是 `TsMsg` 实现的公共壳，有 `BeginTimestamp`、`EndTimestamp`、`HashValues`、`MsgPosition` 与 trace 上下文。具体消息嵌入 `BaseMsg` 和请求结构，例如 `DeleteMsg` 包含基类与 `*msgpb.DeleteRequest`，`InsertMsg` 包含基类与 `*msgpb.InsertRequest`。一个请求中的行数与 hash 数对齐后，才可拆出带相同请求头的子项。

接收包装有两类。`UnmarshaledMsg` 直接持已有 `TsMsg`，`MarshaledMsg` 保存原始 `common.Message` 与从属性抽出的 `msgType`、`msgID`、`timestamp`、`vchannel`、`collectionID` 等。`NewMarshaledMsg` 缺属性或数字不合法会返回数据完整性错误；最底层的 payload 要在调用 `Unmarshal` 才进入 dispatcher。`MsgPosition` 含 `ChannelName`、`MsgID`、`MsgGroup`、`Timestamp`，这个位置由实际 topic 的 basename 和序列化消息 ID 构造，订阅名作组号；它不是业务主键或终端上的提交记录。

队列 ID 与请求类型也不能互换。类型告诉解包表调用哪个函数，决定能否从负载得到 `InsertMsg`；队列 ID 告诉消费者下一次应从哪条记录继续；`MsgGroup` 区分谁消费的组，`Timestamp` 作为业务时间线索。业务集合 ID 从属性里保留字符串形式，方便观测和匹配原始请求，但不是队列 topic 的数值。`ConsumeMsgPack` 还有整批的开始与结束时间、并行对应的起止位置切片；批量外围路径用它汇报进度，一条一条解码时，也不能因为中心值恰好相等就视作逐行持久化已完成。

这些字段有的靠接口方法临时读取，有的会留在包装器里，还有的嵌入类型化消息请求。接收包装上的位置只影响这一次投递或后续还原，不能凭空改掉队列认为已经消费到哪。发送批次也没有把接收端全部状态保存在自己的切片中。开发时把解包前、解包后和业务提交后三种对象分开，就能解释为什么同一个 `ID()` 在不同位置出现，以及为什么读取某一字段无须先构造所有向量。行式与列式的具体数据在 `InsertRequest` 内部，不是两套消息流接口；因此同一路径的接收方还要以版本字段决定如何还原数据，不能只看字段名相似就认定数据结构相同。

## 怎么实现的

### 建端点按 channel 工作，失败不当作空成功

`AsProducer` 依次接收 channel 列表，遇到空字符串就跳出，产生 `CreateProducer` 的请求时传 topic 与压缩开关。创建成功后加锁写入映射和名单；每次调用包有限次退避，重试耗尽最终 panic。消费者 `AsConsumer` 对已登记信道跳过，传订阅名与 `SubscriptionInitialPosition`。取消或超时可以返回错误，登记前需要非空 `pc`。因此，“初始化函数返回错误就什么也没做”也不总成立：不能假定失败时前面的条目一定没创建。

### Produce 拆批后交给不同发送任务

`ComputeProduceChannelIndexes` 在流的生产 channel 数为零时返回空，否则用每个 `HashKeys` 的每个数值对数量取模。`Produce` 对空批轻量返回，无生产者报错。它先试探调用者设的 `repackFunc`。无自定义时看首条的 `Type`：插入走 `InsertRepackFunc`，删除走 `DeleteRepackFunc`，其他类型走 `DefaultRepackFunc`。该选择属于经典分发代码，不证明任意混合类型包共享一个重打包策略安全。

`InsertRepackFunc` 检查插入类型与 `CheckAligned`，并要求行数等于 hash 键数。随后每条请求的每一行变成独立的 `IndexMsg`，目的桶是这行的键。`DeleteRepackFunc` 则检查该删除请求的键数、时间戳、`NumRows` 对齐，只读取 `keys[0]` 选定一个桶，请求本身不拆成多份。两者都使用请求头、集合分区信息与 ID，输出的是 `map[int32]*MsgPack`，每个桶一个包。`DefaultRepackFunc` 要求每条都有首个键，以此放原消息到桶。重打包不是舞台内某个后期步骤，真正发出去之前就已经发生。

### 并发在桶这一级，序列化仍逐条进行

`Produce` 为结果里的每个桶创建一个 `errgroup` 任务。每桶先持生产锁读 endpoint，然后按当前 `v.Msgs` 的顺序遍历，`Marshal` 成载荷，`convertToByteArray` 转换，`GetPorperties` 填元数据，注入 trace 上下文。`Send` 错误传到任务，最终 `eg.Wait` 报告。桶数增加可能增加并发，但同一桶任务并未给每条消息新建 goroutine。并发失败后，别的桶前面的成功不会被回滚或撤回。

`Broadcast` 的入口不计算 hash 桶。它遍历输入消息，重复构造载荷和属性，然后对所有已登记 producer 各自 Send；返回的 ID 按 channel 分组并按调用次数累积。这不是“确保每个分片恰好一份普通插入”的算法。如果第二个 endpoint 失败，前面已经得到 ID 的事实仍在，适合广播标记而非作为都需要事务的更新。

### 订阅后由 goroutine 收消息和更新位置

`receiveMsg` 在接收锁保护下检查 `closed`。循环读 `consumer.Chan()`，首先 `consumer.Ack(msg)`，随后跳过空 payload 和 `CheckIfMessageFromStreaming` 判定的新消息系统产物。它先尝试轻包装 `NewMarshaledMsg`，关键属性不齐时退回 `UnmarshalMsg`，后者也可返回已解对象；解包失败则跳过。以实际 topic basename 构造队列位置，再 `SetPosition` 写入包装，把单条 `ConsumeMsgPack` 放入 `receiveBuf`，期间的流取消也可结束投递等待。Ack 并不等批次在业务内存或段中提交。

### 恢复前先知道保存的是哪个定位

`MsgPosition` 用 topic 的 basename 作 channel，序列化后的底层 ID 作 `MsgID`，subscription 名作 `MsgGroup`，时间戳取包装提供值。`GetLatestMsgID` 读取指定 consumer 的最新位置，查询不替代业务进度。`Seek` 接收多项位置，`includeCurrentMsg` 影响是否纳入当前条。再次消费时如何从订阅通路读取，以及队列是否容忍旧位置，须看适配器与位置恢复策略，不能凭一个 `Seek` 调用就承诺旧数据必定可读完。

### 关流分步骤，两个资源域不互相代替

`Close` 先取消流上下文，使用 `closeRWMutex` 与接收侧协调，以 CAS 从零改一保证重复关闭不会多次关闭 channel。随后关各 `Producer`、`Consumer` 与 `client`，关闭 `receiveBuf`。它不会撤销队列的持久 topic 或把业务数据提交给用户。`SimpleMsgDispatcher` 另包一个过滤通道，使用 `chOnce` 启动，关自身时会关所包 stream；那里有 chan 所有权，不能当作可任意共享的普通广播器。

### 积压与在途，不来自同一个观察

`receiveBuf` 非为空时生产侧还可以继续往队列累积，队列也有自己的缓冲或存储；消费 goroutine 取走某个 `ConsumeMsgPack` 后，业务处理仍可能尚未开始。生产者侧的成功数、接收通道长度、消化完成数与可查询版本分别属于不同观察。加大某个缓冲可容纳更多等待，不等于提高一致性，也不自动提高吞吐。能够解释滞后的是系统各阶段处理速率和背压，而一个局部 chan 只反映局部。

### 哪些成员是批量接口的边界，而非厂家协议

接口返回 `ConsumeMsgPack`，而 `MessageID`、`SubscriptionInitialPosition` 使用队列自己的抽象值；`UnmarshalDispatcher` 用 `MsgType` 映射业务类型的解函数。接口内部不是要求一条记录全程是 `interface{}` protobuf：类型化域对象给分桶和拆包，通用包装给接收，最终才把需要详细校验和执行的业务字段解出来。`ProtoUDFactory` 拿一系列消息类型建立解包表，缺少某类型会返回错误。这和队列能否保留、排序或重放那条消息是两套问题。

## 一次操作里数据怎么变

以一行命中桶 A，另一行命中桶 B 的插入批次为例。初始是一条逻辑 `InsertMsg`，多个 `HashValues` 与同长的各行字段。拆包把每行划归一个 `InsertMsg`，所以现在在工作表里最直接的“包”不是一个整块。两个桶并行执行 marshal 与发送，返回 ID 或错误发生在自己的消息实际送给底层之后，成功后原批次不会回滚。写入端一般不能从一次 `Produce` 得到“两个分片的检索视图已同时更新”的结论。

在接收侧，一个 `common.Message` 先保留底层的 payload 与属性，生成 `MarshaledMsg` 或 `UnmarshaledMsg`，然后设置位置并进接收 chan。接收方可以取走时解成插入请求，以反序列化的字段和同值业务 ID 喂给下游。下游是否把某行当重复、是否在时间内已可查，属于下游的写入和版本门槛。这种延迟并不要求生产端一直滞留一次调用，所以观测者必须投诉时说明阶段，而不是把所有等待都说成发送慢。

以下是按层解释的四本不同的账，不是四种精度测试。它把同一个写入分成一次网络发送、一次队列取用、一次业务识别和最后一次可见性切换。不要用表中的任一行去替代另外一行的验收条件。

| 观察点 | 绑定对象 | 不能顺便推导的事实 |
|---|---|---|
| Send 返回队列 ID | 生产者对应消息的传输结果 | 另一桶成功、接收业务已落盘 |
| 收到 `ConsumeMsgPack` | 接收缓冲中的包装或批对象 | 每条业务字段已验证 |
| 队列 Ack 已执行 | 代 filter 的消费行为或实现定义的确认条件 | 上层提交已经完成 |
| 下游以时间戳写入 | 该行的请求与持久化/内存路径 | 另一节点已对齐可见水位 |

回到两桶的例子，失败可见性也不一致：发送端在桶 A 已经拿到 ID 后遇到桶 B 的超时，应用仍可能看见一条带旧查询视图的记录。应保存足够信息来重试来源批次，并将接收端自己的业务提交记录下来；不能归因于“发送成功了就绝不该重复”。一次成功且没有重试的运行也可能在查询时看见尚未到可见边界的写入，因为队列读取、解码或刷盘与可见时间不属于同一层。生产端看到的是每一步谁返回，查询端看到的是下游何时把数据计入可读范围；两者都真实，只是不在同一条确认链上。

## 关键取舍

选择 Go 的 chan 和 goroutine 作为统一交付，让节点消费循环简单，且能在两次取对象之间做自己的限流。代价是层数多时中间缓冲可掩蔽滞后；看一个 chan 是否有空位不能解释背压最终传到哪一层。选择 `Produce` 桶级并发，使多个 topic 能平行发送，减少大包调用等待；代价是某个桶的失败可能发生在其他桶已经成功后，消费端必须理解重复、恢复与自己的提交进展。

选择自定义 `repackFunc` 让上层不改调用方而换桶策略，可用默认插入按行拆、删除整体选桶来利用存储的主键归属。代价是键与行长度不匹配会提前拒绝，删批乘以分量做法不同，广播请求也不能默认复用按主键路由的产物。

## 边界与常见误解

- 不要认为仓库只有 `MsgStream` 一种写入系统消息的路径。`internal/streamingnode` 有生产者服务及 WAL 客户端，streaming service 还要过滤某些属性标记。本页说明经典批量接口，不会因为它们有相似的生产者名称就合并为同一实现。
- `MsgStream` 不做一次写入原子事务；一条消息的 Send 错误不会撤销已发给其他 channel 的成功项。至少一次的恢复还依赖上游重试与下游幂等，不能由本接口叫“确认”就推出正好一次。
- `Produce` 返回后，消费者也不可能立即检查本批次所有行已完成。删除的拆包并非在权威数据上已经擦除：按 hash bucket 选的删除请求仍由对应下游处理；插入拆行与删除只按首键选桶是不同策略。
- 起始订阅策略里的 Latest 在接口注释特意标注不包含最后一条；要断言的读取边界必须看该模式，不是看你有无“最近”两个汉字。关闭流主要释放本端资源，不删全局 topic 或业务历史；这不等于关闭不会影响还能读到它的其他合法订阅。

## 源码落点

核心入口是 `pkg/mq/msgstream/msgstream.go` 的 `MsgStream`、`MsgPack`、`ConsumeMsgPack`、`ConsumeMsg`、`MarshaledMsg`、`NewMarshaledMsg`、`UnmarshalMsg` 和 `SimpleMsgDispatcher`。消费、生产与批边界读同目录 `mq_msgstream.go` 的 `mqMsgStream`、`AsProducer`、`AsConsumer`、`Produce`、`Broadcast`、`receiveMsg` 与 `Close`；消息形状和拆行函数看 `msg.go`，`repack_func.go` 的三个重打包策略是分桶细节。工厂进入点看 `mq_factory.go`、`common_mq_factory.go` 与 `mqwrapper`；参数和默认值看 `pkg/util/paramtable/service_param.go` 的 `MQCfg`、`ReceiveBufSize`、`MQBufSize`。`unmarshal.go` 的 `ProtoUnmarshalDispatcher` 是通过 `MsgType` 选择解码函数的表。

## 参考

[MsgStream 接口与消息包装](https://github.com/milvus-io/milvus/blob/master/pkg/mq/msgstream/msgstream.go)、[mqMsgStream 批量实现](https://github.com/milvus-io/milvus/blob/master/pkg/mq/msgstream/mq_msgstream.go)、[按桶重打包](https://github.com/milvus-io/milvus/blob/master/pkg/mq/msgstream/repack_func.go)、[队列配置默认值](https://github.com/milvus-io/milvus/blob/master/pkg/util/paramtable/service_param.go)。路径用于定位对应上游文件，具体实现以本机核对为准。

## 与主核 / AI 的关系

Milvus 的向量库主核负责存储、标量与向量过滤、段级别索引和检索。此页的接口只是写入和元数据传播的传送与分组层，不计算相似度，不决定模型或索引选型。AI 应用可以通过插入、删除及 updater 等待可见的语义使用数据库，但不能把异步已发送当成模型训练数据必然已入主核的确认。若做可恢复的 agent 工作流，应先记录业务身份、业务时间戳与重放策略，再按该接口的批粒度管理失败。

<figure class="wiki-viz" data-viz="milvus-msgstream-adapter-layers" data-kind="arch-layers" data-title="逻辑流与队列适配的分层"></figure>

<figure class="wiki-viz" data-viz="milvus-msgstream-buffered-pacing" data-kind="collection-state" data-title="消费缓冲中积压、在途与空闲的示意"></figure>

<figure class="wiki-viz" data-viz="milvus-msgstream-produce-consume-roundtrip" data-kind="sequence-diagram" data-title="生产与消费分属不同生命周期"></figure>
