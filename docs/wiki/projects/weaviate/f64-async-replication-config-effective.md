---
project: weaviate
feature: async-replication-config-effective
title: 异步复制配置：三层优先级、Effective 快照与最近一次状态
page_type: feature
schema_version: 2
refs:
  - path: entities/models/replication_async_config.go
    symbols: [ReplicationAsyncConfig]
  - path: entities/replication/async_config_validation.go
    symbols: [ValidateAsyncConfig, SanitizeAsyncConfig, fieldChecks, MinHashtreeHeight, MaxHashtreeHeight, MinDiffBatchSize, MaxDiffBatchSize, MinPropagationLimit, MaxPropagationLimit, MinPropagationConcurrency, MaxPropagationConcurrency, MinPropagationBatchSize, MaxPropagationBatchSize, MaxDurationMillis]
  - path: adapters/repos/db/index_async_replication.go
    symbols: [asyncReplicationConfigFromModelOrDefaults, asyncReplicationConfigFromModel]
  - path: adapters/repos/db/shard_async_replication.go
    symbols: [AsyncReplicationConfig, asyncReplicationClassOverrides, Effective, getAsyncReplicationStats, hashBeatHostStats, hashBeat, runHashbeatCycle, getHashBeatMaxUpdateTime]
  - path: adapters/repos/db/async_replication_scheduler.go
    symbols: [AsyncReplicationScheduler, nextInterval, runEntry, worker, setQueueDepth]
  - path: entities/models/async_replication_status.go
    symbols: [AsyncReplicationStatus]
  - path: adapters/repos/db/nodes.go
    symbols: [NodeShardStatus]
  - path: entities/replication/config.go
    symbols: [GlobalConfig]
  - path: adapters/repos/db/index.go
    symbols: [asyncReplicationEnabled, asyncReplicationEnabledForShard]
---

# 异步复制配置：三层优先级、Effective 快照与最近一次状态

## 先讲个场景

运维给某个 collection 打开异步复制，想让它每 30 秒比一次差异、每 5 秒快跑一轮、每次最多推 1000 个对象。他在 collection 的 `replicationConfig.asyncConfig` 里填了几个字段，又在运维侧设了一个集群级覆盖值临时把 `propagationDelay` 调小。一轮 `hashBeat` 开始时，调度器必须拿到一份所有字段都已填好的配置，不能出现某个字段还是零值。这份快照由 `AsyncReplicationConfig.Effective` 产出：它按"代码默认值 → 每个 class 的 schema 覆盖 → 全局运行时配置"三层叠加，返回去掉覆盖字段的纯快照。

本页要纠正一个流传的说法：这个子系统里并没有"复制延迟/积压量超阈值就报警"的健康判定，也没有"积压超阈值只报警不拒写"的分支。真实的状态对象只有三个字段，描述的是最近一轮迭代的结果，而不是对延迟或队列积压的持续度量；调度器决定多久再跑一次靠的是本轮是否推送了对象。

<figure class="wiki-viz" data-viz="weaviate-async-config-three-tiers" data-kind="arch-layers" data-title="异步复制配置的三层叠加顺序"></figure>

## 一句话职责

`AsyncReplicationConfig` 把异步复制的所有旋钮收进一份 per-shard 快照，`Effective` 负责按三层优先级合并；`AsyncReplicationScheduler` 按快照里的 `frequency`/`frequencyWhilePropagating` 决定下一次这一分片何时被重新调度；`AsyncReplicationStatus` 只把最近一轮的 `ObjectsPropagated`、`StartDiffTimeUnixMillis`、`TargetNode` 暴露给节点状态。

## 机制是什么

### 一份配置从哪三层来

第一层是 `shard_async_replication.go` 里的一组默认常量：`defaultFrequency = 30 * time.Second`、`defaultFrequencyWhilePropagating = 5 * time.Second`、`defaultLoggingFrequency = 60 * time.Second`、`defaultDiffBatchSize = 1_000`、`defaultPropagationLimit = 1_000`、`defaultPropagationConcurrency = 1`、`defaultPropagationBatchSize = 100`、`defaultPropagationDelay = 30 * time.Second` 等。第二层是每个 class 的 `ReplicationAsyncConfig`，通过 `asyncReplicationConfigFromModel` 解析成 `classOverrides`，每个字段是指针，"未设置"用 `nil` 表示，从而能区分"没填"和"填了 0"。第三层是 `entities/replication/config.go` 的 `GlobalConfig`，字段都是 `*runtime.DynamicValue[T]`，可为空、可在运行时被运维修改。

<figure class="wiki-viz" data-viz="weaviate-async-config-effective-flow" data-kind="flow-chart" data-title="Effective 合并与边界裁剪"></figure>

### 合并规则：指针非空覆盖，全局 > 0 盖过一切

`Effective` 先复制接收者得到 `result`，再逐字段检查 `classOverrides` 里的指针，非空就写入快照；接着处理 `globals` 里的每个 `DynamicValue`：`applyInt` 只在其值大于零时生效，并把它钳在对应字段的 `[min,max]` 范围内，`applyDurPositive` 同理。也就是说，全局运行时值只要被设成正值就压过 class 级设置，把它清零则回落到 class 级、再回落到默认值。最后快照的 `classOverrides` 被清空，返回结果可以直接送往一轮 `hashBeat`，调用方不必再关心来源。

### 边界裁剪在哪里做

class 级设置经 `entities/replication/async_config_validation.go` 的 `ValidateAsyncConfig` 校验：`hashtreeHeight` 必须落在 `[0,20]`（`MinHashtreeHeight`/`MaxHashtreeHeight`），`diffBatchSize` 落在 `[1,10000]`，`propagationLimit` 落在 `[1,100000]`，`propagationConcurrency` 落在 `[1,20]`，`propagationBatchSize` 落在 `[1,1000]`；时长字段必须为正且不超过 `MaxDurationMillis`。`SanitizeAsyncConfig` 提供另一种口径：把非法字段清空、保留合法兄弟字段，各自的错误一起返回。而全局运行时配置走的是钳位而不是拒绝：`ApplyInt` 的超界值会被压到区间端点，避免误设导致哈希树分配过大或直接失败。频次还有自己的下限：`minFrequency = 5 * time.Second`、`minFrequencyWhilePropagating = 1 * time.Second`、`minLoggingFrequency = 1 * time.Second`，低于这个值会在 db 层被抬高，避免空转或刷日志。

### 调度器怎么用这份快照

`AsyncReplicationScheduler.nextInterval` 决定下一轮间隔：本轮 `err != nil` 时用 `cfg.frequency`（`ctx` 被取消则是 24 小时后，且分片即将注销）；本轮 `propagated` 为真时用 `cfg.frequencyWhilePropagating`，否则用 `cfg.frequency`。`runEntry` 每次执行都重新取 `base = s.asyncReplicationConfig` 再调 `base.Effective(*s.index.globalreplicationConfig)` 得到 `cfg`，因此运维改全局值后下一轮立刻生效，不用重建分片；如果运行时改了 `hashtreeHeight`，`runEntry` 会把 `asyncRepNeedsRebuild` 置真，后续触发重建。

### 真正的"状态"只有三个字段

`AsyncReplicationStatus` 的定义只有 `ObjectsPropagated uint64`、`StartDiffTimeUnixMillis int64`、`TargetNode string`。`getAsyncReplicationStats` 从 `asyncReplicationStatsByTargetNode` 取值，按目标节点名排序后返回；其中 `ObjectsPropagated` 取 `localObjectsPropagationCount - objectsNotResolved` 并做下溢保护（用 `max(0,...)`），即"真正推进成功的对象数"，排除了被标记未解决的删除冲突。`hashBeatHostStats` 里有更多内部计数（`hashtreeDiffTook`、`objectDigestsDiffTook`、`localObjectDigestsCount`、`objectsDiffCount`、`localObjectsPropagationTook`），但它们只在调试日志里出现，不进入状态对象。

<figure class="wiki-viz" data-viz="weaviate-async-status-interval-gate" data-kind="flow-chart" data-title="本轮推送与否决定下一次调度间隔"></figure>

## 数据结构长什么样

### 配置结构的三份形态

第一种是生成模型 `ReplicationAsyncConfig`，字段全是指针：`HashtreeHeight`、`Frequency`、`FrequencyWhilePropagating`、`LoggingFrequency`、`DiffBatchSize`、`DiffPerNodeTimeout`、`PrePropagationTimeout`、`PropagationTimeout`、`PropagationLimit`、`PropagationConcurrency`、`PropagationBatchSize`、`PropagationDelay`。第二种是内部解析后的 `AsyncReplicationConfig`，字段全为值类型（如 `frequency time.Duration`、`diffBatchSize int`），并额外带着未合并的 `classOverrides asyncReplicationClassOverrides`——它同样是 12 个指针字段，是 schema 覆盖暂存的所在。第三种是 `GlobalConfig` 里的运行时 `*DynamicValue[T]`，它按名字对应到 `Effective` 中的合并逻辑。

### 校验常量的取值

`MinHashtreeHeight = 0`、`MaxHashtreeHeight = 20`；`MinDiffBatchSize = 1`、`MaxDiffBatchSize = 10_000`；`MinPropagationLimit = 1`、`MaxPropagationLimit = 100_000`；`MinPropagationConcurrency = 1`、`MaxPropagationConcurrency = 20`；`MinPropagationBatchSize = 1`、`MaxPropagationBatchSize = 1_000`。`MaxDurationMillis = int64(math.MaxInt64 / int64(time.Millisecond))`，用来挡住毫秒值转 `time.Duration` 时的回绕。注意 `ValidateAsyncConfig` 的注释特别说明：低于最小值的频率是被接受的，由 db 层钳位，而不是在 schema 层拒绝。

### 统计与状态的数据结构

`hashBeatHostStats` 是每目标节点在本轮的统计：`targetNodeName`、`hashtreeDiffStartTime`、`hashtreeDiffTook`、`objectDigestsDiffTook`、`localObjectDigestsCount`、`objectsDiffCount`、`localObjectsPropagationCount`、`localObjectsPropagationTook`、`objectsNotResolved`。分片把它们按目标节点放在 `asyncReplicationStatsByTargetNode map[string]*hashBeatHostStats` 里，并用 `asyncReplicationStatsMux` 保护；`getAsyncReplicationStats` 读取时只保留三个字段，组合成 `AsyncReplicationStatus`。节点级 `NodeShardStatus` 把这些状态作为 `AsyncReplicationStatus []*AsyncReplicationStatus` 挂在分片信息里，由 `nodes.go` 组装。

### 快照与调度器的容器

`asyncSchedulerEntry` 记录每个分片的下次运行时间与序号，调度器用最小堆 `asyncSchedulerHeap` 挑出到期的条目；`asyncSchedulerResult` 携带 `propagated bool`、`err error`、`cfg AsyncReplicationConfig`，`nextInterval` 只看这几个。`workerWatcher` 每 30 秒轮询一次 `maxWorkers` 配置并调用 `adjustWorkers`，使 `AsyncReplicationSchedulerWorkers` 的变化无需重启即可生效。

### 三份形态之间的转换约定

模型层的指针字段集中在 `entities/models/replication_async_config.go` 这个生成文件里，每个字段的注释同时给出了单位：频率与延迟类字段以毫秒计，超时与日志间隔以秒计，批量与并发类字段是整数计数。内部结构 `AsyncReplicationConfig` 把这些单位统一成 `time.Duration` 或 `int`，转换在 `asyncReplicationConfigFromModel` 里一次做完：`Frequency` 毫秒数乘 `time.Millisecond`，`DiffPerNodeTimeout` 秒数乘 `time.Second`，`HashtreeHeight` 用 `int(*cfg.HashtreeHeight)`。运行时结构 `GlobalConfig` 的字段类型本身就是 `time.Duration` 或 `int`，所以 `Effective` 合并时不需要再换单位，只需按区间钳位、按正值判断。三份形态共用同一套区间常量，测试专门印证了"模型、全局、内部"三层看到的是同一组上下限。

### 单位与语义的对应

读这些字段时要记住它们各自管什么。`hashtreeHeight` 决定每个分片哈希树的层数，层数越高冲突越少但内存越大；`diffBatchSize` 是每批向目标端询问的摘要条数，批越大单次比较越省往返但请求体越大；`frequency` 是「距上一轮完成到下一轮开始」的等待，`frequencyWhilePropagating` 是「上一轮有推送」时的更快再查间隔；`propagationDelay` 是「只传播更新于多久之前的对象」，用来让刚写完正在被后续操作改动的对象稍后再比；`propagationLimit` 是一轮内最多收多少对象，`propagationBatchSize` 是其中每批送多少对象，`propagationConcurrency` 是并行批次数；`loggingFrequency` 只影响日志节流，不影响调度。`prePropagationTimeout` 与 `propagationTimeout` 分别限定「收集要传播对象」与「推送这批对象」两段的时长。这些值都只来自 `Effective` 的快照，`hashBeat` 内部不再另读环境变量。

## 怎么实现的

### 解析阶段：模型到内部值

`asyncReplicationConfigFromModelOrDefaults` 对 nil 的 `ReplicationAsyncConfig` 取默认，然后交给 `asyncReplicationConfigFromModel`。后者先填入全部默认常量，再逐个读取模型指针，非空的写进 `classOverrides`，同时把值拷进 `AsyncReplicationConfig` 对应字段。多租户场景下哈希树高度默认 `defaultHashtreeHeightMultiTenant = 10` 而不是单租户的 16；`minFrequency` 与 `minFrequencyWhilePropagating` 的钳位也在这里完成，所以最终拿到的 `AsyncReplicationConfig` 的基值已经是合法且不低于下限的。

### 合并阶段：Effective 的顺序语义

`Effective` 返回的是副本而非原地修改，因此它可以在一轮循环里被多次使用。`globals` 为空时退化成"默认 + class 覆盖"，与老集群无运行时配置时行为一致；全局值设为 0 时 `applyInt` 跳过，等于"撤销覆盖"。每个 `applyInt` 都带着该字段的区间，因此即使运维把全局值填成越界数字，结果也会被钳在合法范围，而不会传给 `NewHashTree` 或传播预算。需要说明的是，`Effective` 只在 `runEntry` 每次取快照时调用，`hashBeat` 内部不再重读全局配置，所以一轮之内各阶段看到的是同一份值。

### 状态阶段：何时写入、何时清空

`runHashbeatCycle` 在 `hashBeat` 返回统计后，把每个目标节点的 `hashBeatHostStats` 写入 `asyncReplicationStatsByTargetNode`，仅在 `err == nil || errors.Is(err, ErrNoDiffFound)` 且 `stats != nil` 时更新，因此本轮失败不会把上一轮的统计冲掉；若本轮成功且推送数为 0，`stats.localObjectsPropagationCount` 为 0、`propagated` 为假，调度器就回到长间隔。`getAsyncReplicationStats` 用排序后的键遍历保证多次查询顺序稳定。`AsyncReplicationStatus` 的注释也写明 `ObjectsPropagated` 是最近一次迭代的数字，是快照，不是累计计数器。

### 调度阶段：间隔与 worker 数

`nextInterval` 的错误分支优先：`err` 非空时取 `frequency`，若 `frequency <= 0`（理论上的零值快照）退回 `defaultFrequency` 防止热循环；`result.ctx` 被取消时给 24 小时，随后该分片会被注销。正常分支看 `result.propagated`：推送过就用 `frequencyWhilePropagating` 更快再查，没推送则用 `frequency`。`runEntry` 里先执行 `Effective`，再判断哈希树是否就绪，未就绪时直接返回 `hashtree not ready`，由调度器照间隔重试。

### 拒绝还是降级：两条口径

class 级输入走 `ValidateAsyncConfig`，非法值被拒绝并返回带字段名的错误；需要"保留其余设置"时走 `SanitizeAsyncConfig`，它逐个清掉非法字段并收集错误。全局运行时输入不拒绝，而是钳位到区间上限或下限，这样即使误配置也不会让某个分片的异步复制整个起不来。两个口径并存是有意的：写 schema 是显式动作，应尽早发现错误；改全局旋钮是运维高优先级的临时覆盖，应稳健。

### 健康信息换成了什么

没有"延迟超阈值报警"的分支。真正记录健康的是几个度量：`runHashbeatCycle` 在非 `ErrNoDiffFound`、非 `ErrAsyncReplicationNotActive` 的错误上累加 `asyncReplicationIterationFailureCount`，正常完成时记录 `asyncReplicationIterationDuration`，未就绪目标不计入失败；`hashBeat` 开始时 `incAsyncReplicationIterationRunning`、结束时 `dec` 并在错误时走失败计数分支；`propagateObjects` 失败时累加 `asyncReplicationPropagationFailureCount`。长时间连续跳过会由 `noteHashbeatSkip` 在每 20 次时升级成 `Warn` 日志。观测者看这些指标和日志，而不是看一个积压阈值。

### 运行时改配置的影响面

改 `AsyncReplicationSchedulerWorkers` 通过 `workerWatcher` 的轮询调整 worker 池；改 `AsyncReplicationDiffBatchSize`、`AsyncReplicationPropagationBatchSize`、`AsyncReplicationPropagationDelay` 这类字段，会在下一轮 `Effective` 时进入新快照；改 `hashtreeHeight` 会被 `runEntry` 发现高度变化并触发 `rebuildHashtree`，重建有退避逻辑避免失败时静默停摆。

## 一次操作里数据怎么变

运维把某个 class 的 `propagationDelay` 从默认的 30000 毫秒改成 10000 毫秒，同时全局 `async_replication_propagation_delay` 设为 0 表示不覆盖。下一次该分片的 `runEntry` 被调度：它取 `base`，其 `classOverrides.propagationDelay` 指向 10000ms，`Effective` 用外围代码路径合入 `result.propagationDelay = 10s`；`globals.AsyncReplicationPropagationDelay` 的 `Get()` 为 0，`applyDurPositive` 跳过，结果保持 10s。`hashBeat` 调 `getHashBeatMaxUpdateTime` 时用 `s.getHashBeatMaxUpdateTime(config, targetNodeName, targetNodeOverrides)` 得到 `time.Now().Add(-config.propagationDelay).UnixMilli()`，也就是只把更新于 10 秒之前的对象纳入本轮传播；若有目标节点级覆盖（`UpperTimeBound`）则用它取代。于是 `objectsToPropagateWithinRange` 拿 `maxUpdateTime` 过滤本地摘要，最近 10 秒内写入的对象暂时跳过。

之后若本轮推送了对象，`runHashbeatCycle` 记下每个目标节点的 `hashBeatHostStats`，其中 `localObjectsPropagationCount > 0` 让 `propagated` 为真；调度器 `nextInterval` 读到 `propagated = true` 就安排 5 秒后再跑（`defaultFrequencyWhilePropagating`）。`getAsyncReplicationStats` 读到的 `AsyncReplicationStatus` 里，`ObjectsPropagated` 是 `localObjectsPropagationCount - objectsNotResolved`，`StartDiffTimeUnixMillis` 是 `hashtreeDiffStartTime` 的毫秒值，`TargetNode` 是目标节点名——这就是对外能看到的全部"异步复制状态"。若运维随后把全局 `propagationDelay` 设为 5000，下一轮 `Effective` 会把它钳在正值上并覆盖 class 的 10s，回到 5s 的传播延迟窗口，无需改 schema。

再把视角放在节点状态上：`nodes.go` 组装每个分片的 `NodeShardStatus` 时，除了 `ObjectCount`、`VectorIndexingStatus`、`VectorQueueLength`，还会调用 `shard.getAsyncReplicationStats(ctx)` 填 `AsyncReplicationStatus`。对某分片查一次节点信息，得到的是每个目标节点一条状态：`TargetNode` 指出对应主机，`ObjectsPropagated` 是上一轮经 `Overwrite` 成功推进出去的对象数（减去未解决的删除冲突），`StartDiffTimeUnixMillis` 是那一轮哈希树差异开始的时刻。这里没有任何"延迟"或"积压量"字段，也没有阈值比较；运维若想知道复制是否健康，只能看这个对象是否持续更新、数值是否长期为 0，以及调度器的 `async_replication_iteration_failure_count` 等 Prometheus 指标。换言之，健康信息在这套实现里是以"最近一轮的结果 + 专项度量"呈现的，而不是一个延迟告警回路。

轮到一次配置校验时，情形正好相反：某运维给 class 的 `propagationConcurrency` 填了 0，`ValidateAsyncConfig` 会用 `fieldChecks` 里对应的闭包检查 `validateIntRange(int(v), MinPropagationConcurrency, MaxPropagationConcurrency)`，返回 `propagationConcurrency: value 0 out of range: min 1, max 20` 并拒绝这次 schema 提案；如果他只是想把该字段清掉，可以调 `SanitizeAsyncConfig`，得到 `PropagationConcurrency` 被置空、其余合法字段原样保留的副本，同时拿到错误列表。两种结果都产出一份干净的 `ReplicationAsyncConfig`，区别只是"整份拒绝"还是"逐字段丢弃"。而对全局运行时配置，`Effective` 不做拒绝，`applyInt` 把越界值压到区间端点、`applyDurMinFrequency` 把过小的频率抬到下限，最终快照总是可用的。

## 关键取舍

- **默认 + class + 全局三层**：灵活，但优先级来自"全局 > 0 压过一切"的隐式规则，读代码前容易误以为 class 优先。
- **指针区分未设置与零值**：能表达"填了 0"与"没填"；代价是模型和覆盖结构都是指针字段，序列化与比较都更啰嗦。
- **class 拒绝、全局钳位**：写 schema 时严格，运维临时覆盖时宽容，避免一次手误让整个节点异步复制起不来。
- **状态是最近一轮快照而非时间序列**：便宜、无需额外存储，但无法直接回答"过去一小时延迟怎么变"，需要靠度量与日志补足。

## 边界与常见误解

- **源码里没有"复制延迟/积压量超阈值就报警"的健康判定。** `AsyncReplicationStatus` 只有三个字段，`ObjectsPropagated` 是最近一轮的计数，`StartDiffTimeUnixMillis` 是最近一轮起点时间；没有延迟阈值配置项，也没有对应的拒绝写分支。真正判断"是否再快点"的是本轮是否推送过对象。
- **`ValidateAsyncConfig` 的模型自带 `Validate` 方法对异步配置是空操作。** 生成的 `ReplicationAsyncConfig.Validate` 直接返回 `nil`，而校验逻辑在 `entities/replication` 中另行提供。
- **低于下限的频率不是被拒绝的。** 校验注释写明接受并在 db 层钳位；只有负数、溢出这类才是错误。
- **全局配置的优先级高，且作用于集群范围。** 运维改一个全局值会影响所有分片的下一轮 `Effective`，排查时要先确认全局是否为非零。
- **`ObjectsPropagated` 不是累计计数器，也不是复制延迟。** 它是最近一次迭代里成功推进的对象数，未解决的删除冲突被扣掉；用两次采样之差去估算吞吐时，必须考虑中间可能经历多轮调度且失败轮不会刷新该值。
- **低于最小频次的全局配置不会被拒绝。** 频率类的全局覆盖值会被抬到 `minFrequency`（5 秒）或 `minFrequencyWhilePropagating`（1 秒），而不是报错；其他整数字段越界则被钳到区间端点。这是宽容口径，不代表那些值一定适合生产。

## 源码落点

- `entities/models/replication_async_config.go`：`ReplicationAsyncConfig` 的全部字段与说明。
- `entities/replication/async_config_validation.go`：`ValidateAsyncConfig`、`SanitizeAsyncConfig` 与区间常量。
- `adapters/repos/db/index_async_replication.go`：`asyncReplicationConfigFromModelOrDefaults` 与 `asyncReplicationConfigFromModel`。
- `adapters/repos/db/shard_async_replication.go`：`AsyncReplicationConfig`、`Effective`、`getAsyncReplicationStats`、`hashBeatHostStats`。
- `adapters/repos/db/async_replication_scheduler.go`：`nextInterval`、`runEntry`、`workerWatcher`。
- `entities/models/async_replication_status.go`：只含三个字段的 `AsyncReplicationStatus`。

## 参考

- Weaviate 源码 [entities/models/replication_async_config.go](https://github.com/weaviate/weaviate/blob/main/entities/models/replication_async_config.go)
- Weaviate 源码 [entities/replication/async_config_validation.go](https://github.com/weaviate/weaviate/blob/main/entities/replication/async_config_validation.go)
- Weaviate 源码 [adapters/repos/db/async_replication_scheduler.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/async_replication_scheduler.go)

## 与主核 / AI 的关系

给共享记忆库设计异步旁路时，这份"默认 + 局部覆盖 + 运行时覆盖"的三层配置值得直接借鉴：把快照合并成一次纯计算，让每轮工作看到一致的值；把写配置时的拒绝与运维覆盖时的钳位分开，避免误配造成不可用。但状态只暴露三个字段的做法要谨慎照搬：它与观测延迟或积压的需求不匹配，若主核要先感知"复制落后多少"，需要另外记录版本差或时间差，而不是指望这个只含最近一轮结果的对象。
