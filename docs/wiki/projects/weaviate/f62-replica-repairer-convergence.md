---
project: weaviate
feature: replica-repairer-convergence
title: 副本 Repairer：摘要比对、读修复与条件覆写
page_type: feature
schema_version: 2
refs:
  - path: usecases/replica/repairer.go
    symbols: [repairer, repairOne, repairExist, repairBatchPart, iTuple]
  - path: usecases/replica/finder.go
    symbols: [Finder, NewFinder, CheckConsistency, checkShardConsistency, NodeObject, Overwrite]
  - path: usecases/replica/finder_stream.go
    symbols: [readOne, readExistence, readBatchPart, Vote, BoolTuple, tuple]
  - path: usecases/replica/batch.go
    symbols: [IndexedBatch, ShardPart, createBatch, clusterObjectByShard]
  - path: usecases/replica/transport.go
    symbols: [RClient, OverwriteObjects, FullRead, FullReads, DigestReads]
  - path: usecases/objects/replication.go
    symbols: [VObject]
  - path: adapters/repos/db/replication.go
    symbols: [OverwriteObjects, IncomingOverwriteObjects, PutObjectBatch]
  - path: entities/models/replication_config.go
    symbols: [ReplicationConfigDeletionStrategyDeleteOnConflict, ReplicationConfigDeletionStrategyTimeBasedResolution, ReplicationConfigDeletionStrategyNoAutomatedResolution]
  - path: cluster/router/types/repair_response.go
    symbols: [RepairResponse, RepairDigest]
---

# 副本 Repairer：摘要比对、读修复与条件覆写

## 先讲个场景

三副本集群里，节点 A 保存的对象还停在旧时间戳，节点 B 与 C 已经写入更新。用户做一次 `QUORUM` 读取：如果恰好抽到 B 和 C，一致返回新版本；如果抽到 A 与 B，回执票数不够，前台不能直接拿一台的答案。此时 Finder 不重新向用户抛冲突，而是把 A 与 B 的版本交给自己内嵌的 repairer。Repairer 从胜出版本的副本拉取**整个对象**——属性、向量、命名向量、多向量一个不少——再向 A 发送带前提条件的覆写请求。A 收到后还会拿当前本地时间与条件比对；若发现自己在读期间又更新过，就拒绝覆写并报冲突，避免把新数据倒回去。这一页就讲这条从分歧到修补的完整回路：谁是 Repairer，它怎样选赢家、怎样决定删除冲突、什么时候拉整对象、如何保护晚到的写，以及“对象已修复”与“所有节点已收敛”的距离。

<figure class="wiki-viz" data-viz="weaviate-repairer-step-diff-to-overwrite" data-kind="step-machine" data-title="从摘要分歧到条件覆写：repairBatchPart 的推进过程"></figure>

## 一句话职责

`usecases/replica/repairer.go` 的 `repairer` 通过 `Finder` 内嵌的 `finderStream` 被单对象、存在性和批量读调用：比较票的摘要找到失败或分歧后，从获胜副本取完整内容，对落后副本发 `Overwrite` 修补；批量读还用修补结果计算每个对象的 `IsConsistent` 标记。

## 机制是什么

### 它解决什么

**第一，把读请求没有凑够的一致性变成可修补的差异。** 单读 r 的 `readOne` 只在相同 `UpdateTime` 的票数达到门槛时直接返回；没有胜出票或全文票与胜出票不一致就调 `repairOne`。Repairer 以 `lastUTime` 为最大更新时间挑选胜出位置，再用该副本的 `FullRead` 或本地预取内容作为修补源，向每个时间更旧的票所代表的主机发送 `Overwrite`。存在性读走 `repairExist`，拿到内容后按删除标记决定返回真假。

**第二，修补写入本身是条件写。** `objects.VObject` 同时携胜者的 `LastUpdateTimeUnixMilli` 与落后方票面的 `StaleUpdateTime`。服务端 `Index.OverwriteObjects` 收到后读取目标对象的当前摘要；若当前时间与 `StaleUpdateTime` 不相等，除非处于特定的基于时间删除冲突情况，否则返回 `conflict` 而不写。这样 repair 不会覆盖在过去几次读之间刚发生的新一轮写。

**第三，删除冲突必须先于普通修补被处理。** `DeleteOnConflict` 下只要票中出现删除，在 `repairOne` 它直接用最大删除时间向非同样删除的投票写墓碑，读返回 `nil` 对象；`TimeBasedResolution` 则按时间比较存活记录与墓碑，只有在删除不是最大时间时拉活记录向落后票写回；`NoAutomatedResolution` 在删除参与冲突时停止自动裁决，保持可观测的未解决而非挑一个更好的样子。

### 它不解决什么

Repairer 不做全库后台巡检，不逐个分片遍历查找差异；它只在遇到单读、存在性读或检索候选校验这种**已经碰到对象**的读手续里被调用。它也不会把所有副本都写回同一时间点：单读修补只对本次返回的 votes 发请求；批量修补对每张票尝试覆写，但不参与本次查询的节点没有票，不在范围里。如果某个节点恢复并入后出现旧数据，需要新的读或其它复制环节发现差异。

### 上下游是谁

- 输入的气质来自 `finderStream.readOne`、`readExistence`、`readBatchPart` 的投票，以及 `Finder.checkShardConsistency` 的批量摘要。
- 网络操作由注入的 `RClient` 完成：`FullRead`、`FullReads`、`DigestReads`、`Overwrite`、`OverwriteObjects`。
- 服务端落点：`clusterapi` 的集群 RPC 调 `DB.OverwriteObjects`、`Index.OverwriteObjects`；后者按 `StaleUpdateTime` 与当前写入时间判定冲突并在通过后写对象与索引。
- 度量由 `repairer` 的 `metrics` 记录读修复次数、失败与耗时；构造来自 `NewFinder`。

## 数据结构长什么样

### repairer 与三类输入

`repairer` 是嵌入在 `finderStream` 的小结构，持有集合 `class`、读取删除策略的函数 `getDeletionStrategy`、通信接口 `client`、指标 `metrics` 与日志 `logger`。单读喂给它 `[]ObjTuple` 与 `contentIdx`：每个 `ObjTuple` 报出发送者、更新时间、本地副本的回执与 ack。存在性喂 `[]BoolTuple`，时间是 `UTime`、载荷是 `RepairResponse`。批量喂 `[]Vote`，含有时长相同但更细的 `Count []int` 每对象票数。

### 批量过程的数据容器

`repairBatchPart` 为一次修补准备三组长度等于请求对象数的切片。`result` 装最终拉回的 `*storobj.Object`，用于向落后的票发完整属性与向量；`resolved` 是逐对象是否已确定胜者结果的布尔数组，后续影响 `IsConsistent`；`lastTimes` 是每对象一个 `iTuple{S, O, T, Deleted}`，S 指获胜票在 votes 切片的索引，O 指请求内对象位，T 指最大更新时间，Deleted 是出现过的删除标记。`lastDeletionTimes` 独立存每对象最新删除时间；`needsContent` 在拉取之前标记胜者与至少一张票时间不一致。`ms` 只收集需要读取内容的 `iTuple`，用于按主机分组。所有键的标识以请求数组中的位置 `j` 贯穿，UUID 只在发 `FullReads` 与成批 `VObject` 时取出。

### 给远端写的数据：VObject

`VObject` 是写入修复的主体，字段随 `repairer.go` 组装：`ID`、`Deleted`、`LastUpdateTimeUnixMilli`、`StaleUpdateTime`、`LatestObject`（整个模型对象含属性）、`Vector`、`Vectors` 命名向量、`MultiVectors` 多向量。若胜出版本是删除，送去的就是 `Deleted=true` 与删除时间。读取路径上的 `OverwriteObjects` 接受 `[]*objects.VObject`，返回 `[]types.RepairResponse` 数组，每个返还应带对象 ID 与错误文本；某条失败仅扣对应对象的票，而不是把整个批次当一片失败。

### 响应里的摘要字段

`cluster/router/types/repair_response.go` 的 `RepairResponse` 含 `ID`、`Version`、`UpdateTime`、`Err`、`Deleted` 五个字段。读路径的分歧决定主要看 `UpdateTime` 与 `Deleted`；批量用 `UpdateTimeAt(j)` 从 `DigestData[j]` 取出时间。`RepairDigest` 是以 `uuid.UUID` 为形态的另一种线记录，用在端到端摘要比较的二进制通道；读修复函数面对的主要是 `RepairResponse` 切片与客户端放送来的数据。

### 对象索引与分片分区

批量读和修复外的校验共享一组更小的结构。`IndexedBatch` 有 `Data []*storobj.Object` 原始候选对象数组与 `Index []int` 按当前排序取得的原数组下标；`createBatch` 把 `Index` 初始化为零到长度减一的顺序表。`clusterObjectByShard` 按对象 `BelongsToShard` 对下标排序，把相邻且同分片的 `Data`、`Index` 与首个对象的 `Node` 绑成一个 `ShardPart`。`ShardPart.Digests()` 为 `Data[idx]` 逐个取 `ID` 与 `UpdateTime: LastUpdateTimeUnix()`，形成本地票的 `DigestData`；`IsLocal=true` 告诉 `readBatchPart` 这些时间由已有对象提供而非远程摘要。`ObjectIDs()` 则只取对象 ID 用于发出远程 `DigestReads`。修补以 `ShardPart.Index` 把请求内的对象位映射回检索候选数组，不假设各分片之间顺序连续。

### 票数组与重试的边界

`Vote` 是 `BatchReply` 的嵌套体：`Sender` 是回复地址，`IsLocal` 仅对持本地票的一位为真，`DigestData` 保存按请求顺序排列的摘要数组，`Count []int` 与 `Err` 是 repair 过程中的辅助字段。`Count[i]` 的初值是所有摘要概览到的 `len(votes)`，每失败一次就减一；因此它兼作“一致性的票数”，不是网络重试计数。`readOne` 的 `ObjTuple` 只存一票对应的一对象；它没有逐对象的数组，所以用相同 `UpdateTime` 计 ack。这些容器横跨 FRC（Finder、Repairer、Coordinator）边界，全部是值类型切片与指针；返回结果对象以原对象指针携带，`VObject` 是复制出属性与各向量的新请求值。

<figure class="wiki-viz" data-viz="weaviate-repairer-digest-branch" data-kind="flow-chart" data-title="摘要相同不写，不同才拉整对象覆写"></figure>

## 怎么实现的

### 票获胜与修补入口

`readOne` 统计与每个 `UpdateTime` 匹配的 ack，达到 level 的那一秒决定是否 `Deleted`；非删票若正是 `contentIdx` 的完整读，直接返回其中的对象；否则通道耗尽后交 `repairOne`。`repairBatchPart` 对每张票的 `Count[j]` 初始置 `nVotes=len(votes)`，因此只有被显式扣减过票的对象才会在 `readBatchPart` 的最后求和时被拒绝标一致。该实现不依赖对象摘要里是否存有内容哈希；决定谁胜是版本时间戳，内容修复用的是读取回来的真实对象。`ShardPart.Digests` 的注释也说明调用方仅为投影对象时不得直接作为修复载荷，所以胜者与本地票只提供时间，真正写回之前需取完整内容。

### repairOne 与 repairExist 的删除优先分支

`repairOne` 扫完 votes 记下 `deleted`、`deletionTime`（最大删除时间）与 `lastUTime`、`winnerIdx`（最大更新时间）。遇到删除且策略 `DeleteOnConflict`，起一组 goroutine 对每张非同样删除的票用 `v{ID, Deleted:true, LastUpdateTimeUnixMilli:deletionTime, StaleUpdateTime:vote.UTime}` 调 `Overwrite`；返回成功则 `nil` 对象，存在性同样返回 `false`。若策略不是 `TimeBasedResolution` 且存在删除，立即得到 `ErrConflictExistOrDeleted`。只有控制流到达普通路径才检查 `contentIdx` 是否合法：`repairOne` 若本地对象时间不等于 `lastUTime`，让胜出主机 `FullRead` 并确认返回时间仍是 `lastUTime`；`repairExist` 不做本地预取，直接向 `winnerIdx` 请求全文并判断 `resp.UpdateTime()==lastUTime`。拿到胜者后，给每张 `vote.UTime != lastUTime` 的票调 `Overwrite`；输入胜出对象只当作修复来源，并非把它替换本地对象。

### 批量收集获胜版本与两次赋值

扫描先以 `contentIdx` 的本地摘要初始化 `lastTimes`、`lastDeletionTimes` 并把该票 `Count[j]` 置为 `nVotes`。外层轮到其他票时，每个对象若时间严格更大就改 `lastTimes[j]` 为这一票的 `iTuple`，同时把每个 `Vote.Count[j]` 置为 `nVotes`；删除标记按或累积，最大删除时间单独记录。紧接着的循环比较每张票的时间与 `lastTimes[j].T`，只要有一张不同就 `needsContent[j]=true`。`lastTimes[i].Deleted && lastDeletionTimes[i]==lastTimes[i].T` 视为纯墓碑赢家，跳过内容读取；若胜者删除且策略 `DeleteOnConflict`，也直接 `resolved`，因为待写的只是墓碑，不拉实体内容。剩余所需对象放入 `ms` 并准备取正文。

### 批量拉取与失败扣票

`ms` 按获胜票索引 S 排序后分成主机区段，每段在共享错误组的 goroutine 中调 `FullReads(ctx, receiver, class, shard, query)`。读取失败时区段中每个对象 `votes[rid].Count[idx]--`，并写该主机对应槽的 `fetchErrs`；槽位与分区一一对应，避免一个副本失败覆盖另一个错误。成功读取后仍逐对象复查 `UpdateTime` 与 `lastTimes[idx].T`：有变或返回对象为空就扣该获胜票一票并记进 changed，不把该对象放进 result；否则 result 填内容并 `resolved=true`。这里的返回数组 `resolved` 说明胜出版本的内容已知，不等同于稍后修补写入一定成功。

### 批量修补写与回执扣票

其后对每张票组装自己的 `query []*objects.VObject`，并开 `map[string]int` 将 UUID 对应回请求对象位。普通对象要满足时间不同且该票的票数未被扣过（`Count[j]==nVotes`）才写入；删除冲突还分支：`DeleteOnConflict` 只对没有相同删除时间的票写墓碑，其余策略下的删除走时间比较或放弃。每票有 query 才起 goroutine 调 `Overwrite`。返回 RPC 错误或每条 `RepairResponse.Err` 非空都会把对应对象的票数减一；写错误不使 resolved 变假。整理时把 `errors.Join(fetchErrs...)` 与 `errors.Join(writeErrs...)` 合并返回，错误文本按分区或接收副本记下。

### 时间竞争的服务端落点

`Index.OverwriteObjects` 的入口先确认本地分片就绪，对每条更新读目标节点对象的当前摘要：存活对象取 `UpdateTime`，删除对象取删除时间，没有对象视为 0。若 `currUpdateTime != u.StaleUpdateTime`，再比对是否已等于 `lastUpdateTime`（已经追到目标则跳过），否则多半报冲突；普通情况下返回 `RepairResponse{Err:"conflict"}`。它还保留兼容旧删除的策略分支：在 `TimeBasedResolution` 下，本地删除时间未知或早于到达的更新，旧的墓碑不阻止新对象写入。这个检查让晚到的修复不会悄悄盖掉更新的写入。通过校验后，普通对象进入 `PutObjectBatch`，删除调用 `DeleteObject`，两路使用与正常读写一致的落盘途径，而非另开无索引的数据文件。

### 范围与触发时机

Repairer 参与读侧的三个时机：`readOne` 拼不足或出现异时间戳时；`readExistence` 同样时；`CheckConsistency` 的每个分片批次在本地状态与其它摘要不完全一致时。对于 `GetOne` 与 `Exists`，读出错或修补出错会返回给调用方，未修复的对象需要重试；对于检索路径，`CheckConsistency` 的失败只在 `Index` 里记录 error 日志，不截断已返回的检索结果，并用 `IsConsistent` 告诉上层哪些候选没有得到完整确认。Repairer 的 `IncReadRepairCount`/`IncReadRepairFailure` 与耗时由各自函数更新，便于区分读修复尝试与失败。

### 删除策略的三种走向

删除与更新冲突的决定不靠单一的“先来后到”，由集合的删除策略控制。`DeleteOnConflict`：存在删除标记就赢，取所有删除时间里最晚的一个向存活票写墓碑；适合希望删除不复活。`TimeBasedResolution`：并不自动宣布删除获胜，而是比较更新时间，如果存活记录的更新时间比删除时间新，就把它换回；服务端校验也为这种情况提供允许覆盖本地删除的分支。`NoAutomatedResolution` 或其它策略：只要票里涉及删除且未满足特殊处理，不覆写也不把冲突自动落定，在单读中变成 `ErrConflictExistOrDeleted` 或 `repairError`，留给人看。若开批则有些 `resolved` 保持为假，一致标记不设真。

### 性能与安全边界

修复是在线读取的关键路径，单对象修补需一次额外的 `FullRead` 与若干并行 `Overwrite`；批量按获胜主机归并读取，读取阶段只拉需要内容的对象，纯墓碑不拉载荷。`VObject` 的内容来自获胜副本全文，而非调用方的筛选投影；`readBatchPart` 代码注释特别说明不可拿修补结果替换调用方检索结果。`Overwrite` 是集群内 RPC，鉴权依托集群通道；本文件不对终端用户开放接口，Finder 的读取、Replicator 的写入才是由上游调用的入口。所有读修复指标都挂在 `metrics`，失败计数会随修复函数出错误累加。

<figure class="wiki-viz" data-viz="weaviate-repairer-version-converge" data-kind="state-diff" data-title="修复前后三个副本的版本与一致性标记"></figure>

## 一次操作里数据怎么变

假设三副本 QUORUM 读取，A 时间 100，B 时间 101，C 也在读之后补发。投票过程中 B 与 A 的回执各得一票，门槛 2 未达成；`readOne` 的 votes 都是摘要（`contentIdx=-1`），便调 `repairOne`。`repairOne` 找 `lastUTime=101`，因为本地全文票不可用而 `FullRead` B 拿整对象；然后用 B 的向量与属性向 A 发 `Overwrite`，携带目标时间 101 和 `StaleUpdateTime=100`。A 若还停在 100，当前摘要等于注入的 `StaleUpdateTime`，覆写通过；若在读与修复间隙 A 被客户端又写到 102，当前时间既不等于 100 也不等于 101，写返回 conflict 且票数扣减，repair 最终报错，说明这次读取捕获的输家已过期，重试再比。单读中 B 的本地 `contentIdx` 缺失时，胜者对象也有被并行修改的风险：`repairOne` 在 `FullRead` 后另校验返回时间仍为 101，变即报错。若 B 与 A 的票都有全文而胜出票正是本地票，可直接复用本地对象、不需重新拉取，但仍会向时间更旧的主机发修补写。最终 `readOne` 把 `repairOne` 返回的对象或错误交给 `GetOne`，调用方看到的是本轮投票与条件写的结果，而不是所有节点后台同步后的状态。

再如批量检索返回 5 个候选，其中对象 X 本地 90、其它两票 92，对象 Y 本地 100、两票 100。Y 不需要内容而直接 resolved；X 需要，repairBatchPart 把 X 的获胜副本设为 92，用一次 `FullReads` 可取回多个获胜对象并核对时间。写回时只给落后的那张时间 90 的票发送条件覆写，并把票数扣减只用于读失败/写被拒绝的对象。`readBatchPart` 最后判断每个对象是否所有票数全满（`sum == len(votes)*len(votes)`）且 resolved，若 X 成功写回才给候选打 `IsConsistent`；若对象 Y 原本就全部票一致则不必修补也通过。注意 `lastTimes.Deleted` 的累积与 `lastDeletionTimes` 与最大时间的关系：若删除时间旧于是更晚的存活更新，再经 `TimeBasedResolution` 回归；最后 retrieve 的胜者内容与写入成功与否分别体现在 result 与 Count 两个位置。

再如存在性检查，`readExistence` 收到两张时间不同的 `RepairResponse` 摘要时，`repairExist` 会向较大时间的主机 `FullRead` 整个对象而不是只信摘要里的存在标记；若其回复的 `Deleted` 为假，返回值是 `!resp.Deleted`，向不同时间的旧票写回读到的对象或墓碑；读回的时间若不等于票中最大时间则返回冲突。

## 关键取舍

- **版本时间戳对内容摘要。** 读修复找胜者可只靠摘要里的小字段，省掉每次比全文或算哈希；代价是依赖节点时钟及更新时间语义，而不是字节级哈希证明。节点时间偏移下应先校正时间源，否则可能选错“最新”。
- **整对象覆写对字段级补齐。** 代码通过 `Overwrite` 搬运整对象（含向量/多向量），而非逐字段对比修补，保证对象、向量和索引一起收敛；代价是网络传输和重算范围大。批量按对象只取有需要的，降低无关成本。
- **自动裁决对显式未决。** `DeleteOnConflict`、`TimeBasedResolution` 让读服务自动决定胜者；`NoAutomatedResolution` 留下冲突回答更保守，防止错误复活或消失，需要运维显式处理。默认策略由集合配置决定，不能从未设置推断成任一自动策略。
- **前台读修复对后台巡检。** 修复只发生被读到的对象，代价集中在热点路径、收益立即反映给读取；孤立冷数据不会被它扫描找到，需要其他巡检或复制组件。

## 边界与常见误解

- **误区：Repairer 是比较对象哈希再按位拷贝。** 本文件读修复比较的是摘要的更新时间与删除标记，不是内容哈希；获胜后网络取整对象、以 `Overwrite` 写入，并非拷字节。带哈希树的差异预筛和异步复制属于另一条路径，不因为都叫复制或 repair 就等同。
- **误区：拉回胜者内容即代表修好。** `repairBatchPart` 的 `resolved` 只表示胜出版本已知；真正是否写成功由 `Count[j]` 是否遭扣减决定，最后求和到 `nVotes*nVotes` 才标 `IsConsistent`。读取写入失败也可能返回已拿到的最新本地对象，需看标记或失败的 RPC。
- **误区：有时间戳冲突就一律报错，或一律由大的赢。** 存在删除时先看策略：`DeleteOnConflict` 的删除直接赢，`TimeBasedResolution` 比时间，其它策略可能不解决并报错。服务端覆写还会校验 `StaleUpdateTime`，旧的读修复不能覆盖新写入，所以“已知胜者”不等于“立刻可写”。
- **误区：修好本次涉及的票就是全部副本收敛。** 只有产生票的节点会收到条件写；没参与读取的副本没有票、不被写。下一次读可能再拉它进来触发修补，直到各票到达同一时间或写入失败被标记。

## 源码落点

- `usecases/replica/repairer.go`：`repairer`、`repairOne`、`repairExist`、`repairBatchPart` 与 `iTuple`。
- `usecases/replica/finder.go`、`usecases/replica/finder_stream.go`：调用入口 `readOne`、`readExistence`、`readBatchPart`、`checkShardConsistency`。
- `usecases/objects/replication.go`：携带内容、时间与过期前提的 `VObject`。
- `adapters/repos/db/replication.go`：`OverwriteObjects` 当前时间比对、冲突回复与写入落点。
- `entities/models/replication_config.go`：`DeleteOnConflict`、`TimeBasedResolution`、`NoAutomatedResolution` 三个删除策略常量。

## 参考

- Weaviate 源码 [usecases/replica/repairer.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/repairer.go)
- Weaviate 源码 [usecases/replica/finder_stream.go](https://github.com/weaviate/weaviate/blob/main/usecases/replica/finder_stream.go)
- Weaviate 源码 [adapters/repos/db/replication.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/replication.go)

## 与主核 / AI 的关系

对主核新增多副本读或 agent 使用的共享记忆库，Repairer 给出的是一条轻量的读修复设计：前台读取遇到分歧时，由获胜副本供内容、按过期前提条件覆写落后副本，批量结果用每对象标记分辨是否一致。主核可以借鉴其把“选择版本”“获取内容”“条件写入”分成可观测的三件事，并对删除冲突采取显式策略；同时要保留其边界：不依赖后台全盘扫描，不宣称线性化，也不把部分副本写成功误读为所有副本已收敛。
