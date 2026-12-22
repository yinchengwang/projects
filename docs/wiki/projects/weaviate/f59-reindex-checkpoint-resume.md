---
project: weaviate
feature: reindex-checkpoint-resume
title: 索引重建检查点：LastProcessedKey 与断点续跑
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/inverted_reindex_record.go
    symbols: [MigrationCheckpoint, MigrationRecordKey, MigrationRecordIterating, MigrationRecordIterated, MigrationStateIterating, MigrationStateIterated, NewMigrationRecordIterating, encodeMigrationRecord, decodeMigrationRecord, migrationRecordFormatVersion]
  - path: adapters/repos/db/inverted_reindex_record_store.go
    symbols: [MigrationRecordStore, NewMigrationRecordStoreForUnit, Put, Get, Load, publish, loadMigrationRecordFile, writeFileAtomicWithSync, maxMigrationRecordBytes, mayWrite]
  - path: adapters/repos/db/inverted_reindex_task_generic.go
    symbols: [ShardReindexTaskGeneric, recordCheckpoint, flushReindexBuckets, putMigrationRecord, uuidObjectsIteratorAsync, migrationData, indexKey, UuidKeyParser]
  - path: adapters/repos/db/indexcheckpoint/checkpoint.go
    symbols: [Checkpoints, New, Get, Update, UpdateIfNewer, Delete, getID]
---

# 索引重建检查点：LastProcessedKey 与断点续跑

## 先讲个场景

你给一个已有一亿条对象的 Collection 打开了 `filterable`，或者换来一个新分词器想让旧数据按新词重新可分。Weaviate 不会原地改写，而是起一个后台重建任务：扫描对象桶，再写到 staged 桶里，最后把新旧桶对调。问题是这个任务可能要跑几个小时。中途节点重启、租户被停用、或者任务超时被切片——下一次任务从哪里开始？

如果从头扫，一亿条已经扫过的对象要重来；如果什么都不记，就分不清"桶里哪些是已经建好的"。Weaviate 的答案是：把"最后处理到哪个键"写进一份检查点记录，下一次从它之后继续。这一页要讲的不是广义的日志截断，而是索引重建场景下这份记录的字段、落盘方式、什么顺序刷盘、什么时候写、以及它如何决定续跑。开头先给结论：检查点记的是位置（`LastProcessedKey`），不是条数、不是偏移量、也不是版本号。

## 一句话职责

`MigrationCheckpoint` 是 `MigrationRecordIterating` 状态携带的续跑位置：`LastProcessedKey` 存最后一条已处理对象的索引键（默认 16 字节 UUID），`UpdatedAt` 存写入时间；它由 `recordCheckpoint` 在刷完目标属性桶之后写进 `MigrationRecordStore`，下一次任务把它交回 `uuidObjectsIteratorAsync` 作为游标起点。

<figure class="wiki-viz" data-viz="weaviate-reindex-checkpoint-flow" data-kind="flow-chart" data-title="重建检查点：从中断位置续跑的分叉"></figure>

<figure class="wiki-viz" data-viz="weaviate-reindex-checkpoint-segments" data-kind="array-segments" data-title="检查点记录放在哪、由哪几段组成"></figure>

<figure class="wiki-viz" data-viz="weaviate-reindex-checkpoint-diff" data-kind="state-diff" data-title="检查点前后对照：三种中断情形要重做多少"></figure>

## 机制是什么

### 为什么重建需要检查点

Weaviate 的倒排索引重建走"双写 + 后台回填 + 切换"：改模式时先给目标属性开一份 staged 镜像，写入同时落入新旧两个桶；后台任务 `ShardReindexTaskGeneric` 再把历史对象逐条分析、写进 reindex 桶；全部写完后把 staged 桶改名顶替原桶。这个回填是 I/O 与 CPU 都很重的工作——读对象、解析、按新分词器重新切词、写倒排。对一个大分片来说一次跑不完是常态。

于是系统需要一种"进度备忘录"。它的最小内容只有一个：**键**。对象桶是按 UUID 排序的 LSM 桶，扫描器用游标按顺序读，只要知道最后一个成功处理的键，下一次对同一种前缀的键做 `Seek` 就能接着往下走。这正是"检查点"三个字在此处的含义：一个单调前进的游标位置。

### 记录的三种身份：版本、策略、单元

`MigrationRecordKey` 由三部分组成：

```go
type MigrationRecordKey struct {
    TaskVersion  uint64                `json:"taskVersion"`
    StrategyCode MigrationStrategyCode `json:"strategyCode"`
    UnitID       string                `json:"unitID"`
}
```

`TaskVersion` 是分布式任务版本号，必须大于零；`StrategyCode` 是八种迁移策略之一（例如 `searchable_retokenize`、`enable_filterable`），并且按注释属于**持久化磁盘格式**——已发布的取值永不重命名、永不复用；`UnitID` 是 `MigrationUnitID(shardName, nodeName)` 拼出的单元名，用双下划线连接。三者合成一个文件名：`fmt.Sprintf("%d_%s_%s.json", ...)`。注释说得很直白：备份与分片搬迁会把另一个副本的记录文件落到本机分片下，如果文件名里不带单元名，下一次本地写入就会把它毁掉。所以键就是文件名，文件名就是身份。

### 记录的状态机

一条记录不是只有"检查点"一种形态。`MigrationState` 依次是 `iterating`、`iterated`、`merged`、`swapped`、`promoted`，对应五个具体类型：`MigrationRecordIterating`、`MigrationRecordIterated`、`MigrationRecordMerged`、`MigrationRecordSwapped`、`MigrationRecordPromoted`。只有 `iterating` 这一态**携带** `MigrationCheckpoint`；`encodeMigrationRecord` 会把记录序列化成信封 `migrationRecordEnvelope`，解码时 `requireBlocks` 校验：`checkpoint` 块必须与 `iterating` 状态成对出现，`flip` 块必须与 `swapped`、`promoted` 成对出现。`FormatVersion` 固定为 `migrationRecordFormatVersion`，不等于它的文件被解成"无法理解"。

这种"块随状态走"的设计让续跑语义变得干净：只要记录还是 `iterating`，检查点就一定在；一旦进入 `iterated`，就说明扫描已经完成，之后的状态由 `flip` 块接管，检查点没有存在的必要了。

### 落在哪、长什么样

记录不在对象桶里，而是在分片目录下的 `.migrations/records/`。`NewMigrationRecordStoreForUnit` 把目录拼成 `filepath.Join(lsmPath, migrationsDir, migrationRecordsDirName)`，写入用 `writeFileAtomicWithSync`：先 `os.CreateTemp` 写临时文件、`Sync`、关闭，再 `diskio.RenameAndSync` 改名并同步目录项。`MigrationRecordStore` 把文件读进内存 map，`Get(key)` 只读 map 不碰磁盘——注释解释了这个选择：激活租户时 `Load` 跑在 Raft apply 循环上，任何落盘的读都会拖住日志。

还需要注意一个硬上限：`maxMigrationRecordBytes` 是 8 MiB，超限的文件在加载时不算"不存在"，而算"无法理解"——因为没读懂的文件可能指向不该回收的目录。

### 检查点可能是空的

`NewMigrationRecordIterating(subject, MigrationCheckpoint{})` 会写入一个空的检查点，这是任务刚起步时的形态。`LastProcessedKey` 是 `[]byte` 且带 `omitempty`，空就是"还没处理过任何对象"。续跑逻辑据此分叉：键为空时游标走 `First()`，非空时 `Seek` 后跳过等值项。

## 数据结构长什么样

`MigrationCheckpoint` 在整个记录体系里的位置如下：

```
migrationRecordEnvelope {
    formatVersion int              // = migrationRecordFormatVersion (1)
    state         MigrationState   // iterating | iterated | merged | swapped | promoted
    subject       MigrationSubject // key / taskID / migrationType / iterationCutoff / props{...}
    checkpoint    *MigrationCheckpoint  // 仅 iterating 态存在
    flip          *migrationFlipEnvelope // 仅 swapped / promoted 态存在
}
MigrationCheckpoint {
    LastProcessedKey []byte    `json:"lastProcessedKey,omitempty"`  // 游标位置
    UpdatedAt        time.Time `json:"updatedAt"`                  // 写入时刻
}
```

字段逐个看：

- `LastProcessedKey` 的语义是"已处理过的最后一条对象键"。它不是 docID，不是文件字节偏移，也不是序号。默认实现在 `uuidObjectsIteratorAsync` 里用 `keyParse(k)` 解析对象桶的原始键，`UuidKeyParser.FromBytes` 直接把它包成 `uuidBytes`——也就是 16 字节二进制 UUID。服务异常退出时由调用方传入 `keyParser` 的产物，测试里也用 16 字节键构造。
- `UpdatedAt` 是写入时刻，由 `recordCheckpoint` 用 `time.Now()` 填入。它只做记录，续跑不用它选位置。
- `Subject` 里的 `IterationCutoff` 与主组字段不参与续跑定位，但它决定另一层语义：扫描时 `obj.LastUpdateTimeUnix() < reindexStarted.UnixMilli()` 才重新分析，更新的对象由双写负责。续跑依靠的是键，而"哪些对象算这次任务的责任"依靠的是这个截止时间。

磁盘上的最终形态是 JSON 信封：`encodeMigrationEnvelope` 先 `validateMigrationEnvelope`，再 `json.MarshalIndent`，得到带缩进的可读文件；名字是 `{taskVersion}_{strategyCode}_{unitID}.json`。文件可以被人读、被人比对，源码注释特意提醒：没有属性或没有集合的记录不可能被执行，文件留着只能靠人工删除。

续跑读取走的是 `MigrationRecordStore.Get`：从内存 map 按记录键取回记录；任务拿到后做类型断言 `rec.(MigrationRecordIterating)`，失败就认为"重建已完成，无事可做"。键缺省时 `migrationRecord` 返回 `false`，上层按没有记录处理。

除了检查点本身，一条记录还必须带上足够多的"身份字段"，才能在重启后被无歧义地解读：`MigrationSubject` 记录了这次迁移归属的 `Collection`、每种策略对应的 `BucketStrategy`、源与目标分词器（`OriginalTokenization` 与 `TargetTokenization`），以及 `IterationCutoff`。这些字段被一起写进同一个信封，意味着续跑不需要再向 schema 或任务表打听"这个检查点是哪次迁移的"——记录自描述，谁能读懂它谁就能从正确的位置按正确的规则接着处理。`Props` 更进一步为每个属性固定了 `Staged`、`Canonical`、`Sidecar` 三个目录名；注释解释了这个设计的用意：命名一个目录就等于声明拥有它，一个没有列进记录的属性目录是不可写的。这样一来，检查点所在文件不仅告诉引擎"扫到哪了"，还告诉它"哪些目录属于这次迁移、哪些不属于"。最后，整条记录的大小被限制在 `maxMigrationRecordBytes` 以内，因为每条检查点写入都是一次整文件替换——记录不能无限膨胀，否则每次推进进度都变成一次大 IO。

用表格把三层内容对齐如下：

| 层次 | 字段 | 决定什么 | 续跑时怎么用 |
|---|---|---|---|
| 文件身份 | `TaskVersion` / `StrategyCode` / `UnitID` | 记录属于哪次任务、哪种策略、哪个副本 | 用 `Get` 精确取回自己的记录 |
| 状态 | `state` 与所选块 | 扫描中、已扫描、已合并、已切换、已提升 | 只有 `iterating` 才继续扫描 |
| 位置 | `LastProcessedKey` 与 `UpdatedAt` | 已处理到哪个键、何时写下 | 非空即 `Seek` 后跳过；空即从头 |

## 怎么实现的

### 第 1 步：判断能不能续跑

`ShardReindexTaskGeneric` 的扫描入口先确认属性列表非空、记录存在且状态为 `iterating`。记录状态的类型断言同时决定了后续分支：处于 `iterated` 等后续状态的记录不会再被扫描覆盖。确认之后取 `subject := iterating.Subject()` 与 `lastStoredKey := t.keyParser.FromBytes(iterating.Checkpoint().LastProcessedKey)`，用 `lastStoredKey.Clone()` 初始化一个可变的 `lastProcessedKey` 变量。这个克隆很关键：游标位置在内存里会被后续每一条数据改写，而写盘成功之前 `lastStoredKey` 仍是持久化的旧位置，两者分开才能在出错时只写已确认的部分。

### 第 2 步：读键而不是读状态

续跑位置的物理含义落在 `uuidObjectsIteratorAsync` 里，只有几行：

```go
k, v = cursor.First()                          // lastKey == nil：从头
// 否则：cursor.Seek(key)，若 k 恰好等于 key 再 cursor.Next()
```

游标是 `bucket.CursorOnDisk()`，读的只有磁盘段。这带来一个必须理解的前提：位置是按**键**比较的，不是按内存或按提交序。`Seek` 找到第一个不小于保存键的条目，如果正好等于则再 `Next()` 跳过，于是上次处理过的那条不会被重复处理，也不会被漏掉。键的字节序与游标的排序一致，这是这套续跑成立的隐含契约。

### 第 3 步：每处理一条，推进一个内存值

主循环从 `mdCh` 收 `*migrationData`（`key`、`docID`、`props`、`err`）。对每条数据，先按属性名单把解析结果写进对应 bucket；无论有没有解析出索引项（`len(md.props) == 0` 也算处理过），都会执行 `lastProcessedKey = md.key`。注释里有一行很关键：删除墓碑这类没有属性的对象同样算作已处理，否则它们会造成无限重扫。

越新的对象（`LastUpdateTimeUnix() >= reindexStarted`）不会重新分析，但会带着 `key` 发出一个空 `props` 的 `migrationData`——它仍然在推进检查点。这条路径保证了双写后的新对象不会被后续的旧对象判断误读，也保证游标不会在同一个位置卡住。

### 第 4 步：熔断点由时间与计数共同决定

什么时候停下来写检查点？循环里有一个判断：`breakCh <- processedCount%t.config.checkProcessingEveryNoObjects == 0 && time.Since(processingStarted) > t.config.processingDuration`。两个条件同时成立才发出中断信号：处理条数达到配置的间隔，且单次扫描已持续超过设定时长。处理条数还驱动着进度上报，`progressCallback` 收到 `processedCount/totalObjects`，并被夹到 `0.99` 以内，理由是完成与否只能由循环真正结束来判断。

配置项命名在任务构造时注入。它们不是编译期常量，所以调优点是清楚的：间隔越小、时长越短，检查点越频繁、单次扫描越碎；反过来，一次扫描越长，重启后要重做的行数越多。

### 第 5 步：写完桶再写位置——刷盘顺序是核心

`recordCheckpoint(shard, subject, lastProcessedKey)` 做的第一件事不是写文件，而是：

```go
t.flushReindexBuckets(shard, subject.Properties(), "recording iteration progress")
```

它遍历 `subject.Properties()`，对每个属性桶调用 `FlushAndSwitch`。注释一句话点破后果：**续跑会越过检查点，未刷盘的倒排项会丢。** 所以必须先让这批写入真正成为不可变段，再把它们的最后一个键写成检查点。只有循环因为超出时间片而中断时，`flushReindexBuckets` 用的是同一份属性名单——`subject.Properties()` 按属性名排序返回，保证每一轮刷新的桶顺序一致。

刷盘成功后，`recordCheckpoint` 用 `NewMigrationRecordIterating(subject, MigrationCheckpoint{LastProcessedKey: lastProcessedKey.Clone().Bytes(), UpdatedAt: time.Now()})` 构造新记录，交给 `putMigrationRecord`，最终落到 `store.Put(rec)`。

### 第 6 步：`Put` 内部怎么保证这条位置不掉

`MigrationRecordStore.Put` 的顺序是：先 `encodeMigrationRecord` 编码并校验；拿 `writeMu`；`mayWrite` 检查存储有没有无法理解的记录；`mkdir` 两级建目录并同步父目录；`writeFileAtomic` 写临时文件、同步、改名。文件写完才在 `mu` 下更新内存 map，并清掉该键的 `wedged` 与 `deferredPromotions` 标记。

`mayWrite` 值得单独说：只要存储里有任意一条读不懂的记录，**所有**写入都被拒绝，报错说"这份存储无法回答这里已经记了什么"。这是保守的一致性选择——一份读不懂的记录可能指向同一批目录，在看不到它的情况下做出的写决定就建在看不见的状态上。写入失败还有一层细节 `adoptIfPublished`：改名先于同步，失败后文件可能已经可见，于是回读并比较内容，一致则把内存也推进到新记录，避免同一进程一直读到旧位置。这条细节解释了为什么内存与磁盘的推进不是简单的先后关系。

### 第 7 步：续跑只有两种入口

正常完成一轮扫描时（`finished == true`），写检查点之后还必须刷桶，然后写 `iterated` 记录——`NewMigrationRecordIterated(subject)` 不再携带检查点。如果扫描被时间片打断（`finished == false`），或者循环里遇到错误、取消，则同一个 `recordCheckpoint` 会把这个已推进到的 `lastProcessedKey` 写下来。

错误路径上有一段 `defer`：只要 `err != nil` 且内存位置相对 `lastStoredKey` 有变化，就尝试记录 "progress on error"，即使它自己出错也只记一条告警、不覆盖原错误。这里的选择是：主错误优先，能保住多少进度就保住多少。取消（`ctx.Err()`）走的是同一个出口，因为取消同样发生在中途，已经处理过的行仍然是有效进度。

`lastStoredKey = lastProcessedKey.Clone()` 在写成功后更新，形成"内存领先、磁盘落后、写成功才追平"的模式。下一次调用同一个任务（或同一任务的新一次运行）就会从这里取回位置。

### 第 8 步：完成后的清理与不信任边界

`iterated` 记录意味着检查点使命结束；之后的 `merged`、`swapped`、`promoted` 阶段由 `flip` 块记录目录改名、重命名来源与空目录判定。`MigrationRecordStore.Load` 在分片加载时把目录里的文件全扫一遍，按记录键分成本地、外来、读不懂三组：外来的是别的副本的单元，不会被采纳为本地任务；读不懂的保留文件并拒绝所有破坏性动作，日志以 `error` 级别汇总，提醒"文件不会被自动删除"。

为什么外来记录如此严格？注释说得很清楚：副本拷贝或备份恢复会把另一个副本的记录文件放进本分片，如果本地把它当自己的，它会被授予一个本地 worker 并不持有的 seal，然后被当成本地工作去调和。`MigrationRecordKey` 里塞入 `UnitID`、`foreignUnit` 在加载时按 `unitID` 过滤，都是为这条边界服务的。

## 一次操作里数据怎么变

按时间线看一个对象处理到中断的全过程（以 `iterating` 状态、空检查点起步为例）：

1. 任务启动，记录为 `iterating`、`checkpoint.LastProcessedKey` 为空。加载器 `uuidObjectsIteratorAsync` 看到 `lastKey == nil`，游标 `First()` 落到对象桶第一条。
2. 第一条对象的键 `K1` 经 `keyParse` 变成 `uuidBytes`，属性经 `AnalyzeObjectForMigrationWithOverlay` 分析，写入各属性 reindex bucket 的 memtable。循环内存里 `lastProcessedKey = K1`。
3. 第二条 `K2` 同理。此时若尚未到打断条件，内存里位置是 `K2`，磁盘上的记录还是空，桶里可能还有未刷的 memtable。
4. 达到 `checkProcessingEveryNoObjects` 且耗时超过 `processingDuration`，循环发出中断。退出循环后，`lastProcessedKey`（比如 `K5000`）与 `lastStoredKey`（空）比较不等，进入 `recordCheckpoint`。
5. `flushReindexBuckets` 对 `subject.Properties()` 排序后的每个属性桶 `FlushAndSwitch`，memtable 变成常量段，旧段保留。这一步决定"已写入"成为"可被游标读到"。
6. `Put` 写新记录：临时文件 → `Sync` → 改名 → 同目录内容入内存 map。此时磁盘上 `{taskVersion}_{strategy}_unitid.json` 的 `checkpoint.lastProcessedKey` 变为 `K5000` 的 16 字节、`updatedAt` 为当前时间，状态仍是 `iterating`。
7. 进程崩溃或注意力被别的租户抢占后，下一次运行 `Get` 带回这条记录，`lastStoredKey = K5000`；游标 `Seek(K5000)` 命中后再 `Next()`，从 `K5001` 继续。桶里 `K1..K5000` 的倒排已经落成段，不会被重复分析；至多重新处理 `K5001` 之后仍在内存里没来得及刷的部分。
8. 若循环读到 `cursor.Next()` 返回 `nil`，收到 `mdCh` 的 `nil` 哨兵，`finished = true`。写检查点后执行 `flushReindexBuckets(..., "recording the rebuild complete")`，再 `putMigrationRecord(NewMigrationRecordIterated(subject))`——检查点一次性消失，信封里只剩 `state` 与 `subject`。

几个值得注意的边界状态：如果 `md.err` 出现，退出时同样尝试记录进度，但返回的错误是数据错误而不是进度写入错误；如果 `ctx` 已取消，流程停在 `ctx.Err()` 并尝试把已处理键写下来，写入自己的失败只记日志。还有 `wedged` 标记：某条记录被判定"这个构建上无法推进"，它只在内存里，重启加载后清空并由下一轮重新推导——它不是磁盘字段，也不参与续跑位置。

把一次中断放进对象桶的视角再看一遍：桶里可能同时存在磁盘段与尚未刷新的 memtable，`FlushAndSwitch` 的作用是让"上一次检查点之后写入的那些倒排项"从 memtable 转入可被 `CursorOnDisk` 读到的段，并且保证这个过程与后续读游标之间存在清晰的先后关系（源码注释提到同一个 `flushAndSwitchMu` 让多个并发刷新串行化）。如果检查点写在了刷盘之前，重启后的 `Seek` 会越过那些只存在于内存的倒排；如果刷盘成功而检查点没写成，重启只是从更早的位置重做一遍——对覆盖式写入来说正确但更慢。这就是"先刷桶、后写位置"的全部含义：它把不确定性都放在"多做一遍"这一侧，而不是"少做一遍"那一侧。`iterated` 的路径同理：该状态是扫描已完成的断言，所以写它之前必须先刷桶，确保断言为真。

## 关键取舍

**用键定位而不是用序号或偏移量。** 对象桶的段会合并、memtable 会刷成一个新段，文件级偏移量没有任何稳定含义；docID 也不按字典序排列。16 字节 UUID 键是桶里稳定、可比较、可二分查找的东西，游标 `Seek` 天然支持。代价是检查点依赖"键的字节序 = 游标的顺序"，若未来键解析变化，旧检查点可能不可用——所以记录里有 `formatVersion` 与策略码作为格式的一部分。

**用文件而不是 BoltDB。** 同一仓库里另有一个 `indexcheckpoint` 包，用 BoltDB 存 `uint64` 计数，键是 `shardID` 或 `shardID_targetVector`，`UpdateIfNewer` 拒绝把计数往小改，`DeleteShard` 按精确键删除。它记录的是"数值型进度"，适合单调整数；而重建检查点要记的是可变长键、要带状态机、要与目录改名绑定，JSON 信封 + 原子改名更能表达。代价是每次写都要序列化整个记录、写临时文件、两次同步；对大分片来说这意味着检查点不能太频繁。

**先刷桶后写位置，而不是反过来。** 反过来会出现"记录说已处理到 `K5000`，但倒排还在 memtable 里"的崩溃窗口，续跑会越过这些行，数据永久缺失。先刷再写多花一次 `FlushAndSwitch`，但把窗口变成"可能重做几条"，从丢数据变成可接受的重放。源码注释在完成路径上也强调同一件事：必须 `flush` 之后才能写 `iterated`，否则被 `SIGKILL` 打断就会留下一条声称行已落盘的记录。

**出错也要尝试写检查点。** 错误与取消都走 `recordCheckpoint`，因为已处理行是确定的；但写入失败并不覆盖主错误，调用者看到的是真正出错的原因。这是一个"尽力而为的进度保存"，不是事务性保证。

**严格失败关闭。** 存储里只要有一条读不懂的记录，`mayWrite` 就拒绝一切写入；外来单元记录不参与本地任务；`Load` 读不懂的文件不删除、保留并报错。这会牺牲可用性（一个坏文件能让本分片的重建全停），换来的是绝不会基于看不见的状态去删目录、改桶名。

## 边界与常见误解

**误解一：以为检查点只省"重放日志"的时间。** 本页讲的重建检查点省的是"重新扫描对象桶、重新分析、重新写倒排"的时间。它与 LSM 段的 WAL 重放是两回事：段文件自己的恢复由 `SegmentGroup` 与提交日志负责，而这里记录的是重索引任务这一更长链条的游标。两者都叫"恢复起点"，但恢复的加工过程不同。

**误解二：以为它像 WAL 截断那样定期回收旧日志。** 这份记录的每次 `Put` 是整文件替换；它不负责日志截断，也不记录旧的 LSM 段文件名。`migration-record` 文件与属性桶的段文件没有引用关系，删除它只需按记录键 `Remove`。真正的旧段回收由段组合并完成。

**误解三：以为续跑从"最后一次成功写入"的位置开始。** 它从内存中的 `lastProcessedKey` 写下的位置开始；在 `FlushAndSwitch` 之后、`Put` 成功之前的崩溃，会让"已刷的段比检查点新"，下一次会重做少量对象。重建写的是幂等的覆盖式倒排项，重复处理不产生错误结果；反过来检查点比数据新才会丢行，源码通过顺序排除了这一点。

**误解四：以为 `UpdatedAt` 用于选最新记录。** 它只是一个观测字段，续跑只用键；同一键的记录文件只有一份，由 `writeFileAtomic` 覆盖。多版本并存的是不同 `taskVersion` 的文件，它们靠文件名里的策略与单元区分，不会互相覆盖。

**误解五：以为中断条件只要时间到了就触发。** 判断是"计数取模为零且已超时"，两者缺一不可。所以时间到了但条数没到格子时，循环继续跑；配置的 `checkProcessingEveryNoObjects` 必须为正，否则取模与间隔判断会退化。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `adapters/repos/db/inverted_reindex_record.go` | `MigrationCheckpoint` / `MigrationRecordIterating` / `MigrationRecordKey` | 检查点字段与记录身份、文件名 |
| `adapters/repos/db/inverted_reindex_record.go` | `encodeMigrationRecord` / `decodeMigrationRecord` / `requireBlocks` | 信封编解码与块与状态的配对校验 |
| `adapters/repos/db/inverted_reindex_record_store.go` | `MigrationRecordStore` / `Put` / `Get` / `Load` / `mayWrite` | 记录的内存镜像、原子写与失败关闭 |
| `adapters/repos/db/inverted_reindex_record_store.go` | `writeFileAtomicWithSync` / `loadMigrationRecordFile` | 临时文件 + 同步 + 改名；8 MiB 读上限 |
| `adapters/repos/db/inverted_reindex_task_generic.go` | `recordCheckpoint` / `flushReindexBuckets` / `putMigrationRecord` | 先刷桶后写住置，构造 `iterating` 记录 |
| `adapters/repos/db/inverted_reindex_task_generic.go` | `uuidObjectsIteratorAsync` / `migrationData` / `indexKey` / `UuidKeyParser` | 按保存键 `Seek` 续跑的对象扫描器 |
| `adapters/repos/db/indexcheckpoint/checkpoint.go` | `Checkpoints` / `UpdateIfNewer` / `Update` / `Get` | 另一份 BoltDB 数值检查点的对照实现 |

## 参考

- [Weaviate 源码：inverted_reindex_record.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted_reindex_record.go)：检查点字段、记录状态与信封校验。
- [Weaviate 源码：inverted_reindex_task_generic.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted_reindex_task_generic.go)：扫描循环、刷新与检查点写入。
- [Weaviate 源码：inverted_reindex_record_store.go](https://github.com/weaviate/weaviate/blob/main/adapters/repos/db/inverted_reindex_record_store.go)：原子写、加载与外来单元隔离。
- [Weaviate 文档：Reindexing / 属性索引配置](https://docs.weaviate.io/weaviate/config-refs/schema)：重建索引的用户入口。

## 与主核 / AI 的关系

索引重建的检查点是一种"按稳定键续跑"的通用模式。对 AI 工程有三条可迁移的经验。其一，**游标要建在键上，而不是位置编号上**——任何会有合并、压缩、重排的存储（LSM 桶、向量段的 HNSW 图、合并后的倒排段）里，文件偏移与插入序号都会失效，而排序键和 `Seek` 语义是长期稳定的；续跑任务只要保存"最后一个已确认的键"就能冷淡迁移过去。其二，**先让产出可见，再宣布进度**——本项目把 `FlushAndSwitch` 放在 `recordCheckpoint` 之前、把完成的 `iterated` 放在刷桶之后，本质是"数据落在可读位置之后才推进游标"。把这个顺序反过来，任何"从中间重启"的系统都会丢数据；这也是向量库把 chunk 级 checkpoint 写进任务记录、而不是把内存里已处理到的编号存起来的原因。其三，**保留记录也保留状态机**——检查点并非随时可写的独立数值，它必须和"这次迁移在哪个阶段、哪些目录归你"绑在一起；真正的续跑系统把进度、身份与阶段性产物作为一个整体记录，才能在重启后区分"接着做"、"已经做完"与"不是我的活"。
