---
project: bleve
feature: zap-dict-postings-persist
title: zap 段文件的落盘与加载：插件边界、bolt 谱系与版本校验
page_type: feature
schema_version: 2
refs:
  - path: index/scorch/segment_plugin.go
    symbols: [SegmentPlugin, RegisterSegmentPlugin, chooseSegmentPlugin, loadSegmentPlugin, Type, Version, OpenUsing]
  - path: index/scorch/persister.go
    symbols: [persistToDirectory, copyToDirectory, prepareBoltSnapshot, persistSnapshotDirect, zapFileName, loadSnapshot, loadSegment]
  - path: index/scorch/snapshot_index.go
    symbols: [newIndexSnapshotFieldDict, Dictionary, Cardinality]
  - path: index/scorch/snapshot_segment.go
    symbols: [SegmentSnapshot, mmaped, FileSize]
  - path: index/scorch/introducer.go
    symbols: [introducePersist, persisted]
---

# zap 段文件的落盘与加载：插件边界、bolt 谱系与版本校验

## 先讲个场景

一批文档写进 Scorch 后，最初只存在于内存里——`segPlugin.NewUsing` 造出的段是一个 `UnpersistedSegment`。进程一旦退出，这批数据就没了。要让它重启后还在，必须做两件事：把段的内容写成一个磁盘文件，并且记住「哪个快照引用了哪些段文件」。第二件事比第一件更容易被忽略：光有 `.zap` 文件不够，重启时得知道这些文件属于哪个快照、每个段的删除位图是什么、用的是哪个版本的段格式。Scorch 的做法是把「段文件」与「快照谱系」分开存——段内容写进 `%012x.zap` 文件，谱系写进 `root.bolt` 这个 bolt 数据库。段格式本身（字典怎么压、postings 怎么差分）不在主仓里，而是 `zapx` 子模块的事；主仓只守着一条窄窄的 `SegmentPlugin` 接口，负责调用它、记录它的版本、在重启时按版本把它找回来。

这条边界是理解 f12 的关键。清单把这一页叫「zap 字典与倒排的落盘」，但严格地说，**主仓并不实现字典与倒排的字节布局**——它只实现「何时落盘、写进哪个文件、如何记录版本、加载时如何校验」。真正的 FST 前缀压缩、DocId 差分编码在 `github.com/blevesearch/zapx/v11` 到 `v17` 七个独立模块里，主仓通过 `segment_plugin.go` 的 `init()` 把它们注册进来。写页时若把 zapx 内部的编码细节当成主仓机制来写，就会造出源码里查不到的东西——所以这一页讲的是**落盘与加载这条可验证的链路**，并在边界处明确标出「再往里属于 zapx」。

## 一句话职责

把内存段通过 `SegmentPlugin` 的持久化接口写成 `.zap` 文件，把段的文件名、删除位图与段类型/版本写进 `root.bolt` 的快照谱系，重启时按记录的版本选回同一个插件重新打开段。

## 机制是什么

### 段格式是插件，不是主仓代码

`index/scorch/segment_plugin.go` 里，`SegmentPlugin` 接口定义了主仓对段实现要求的全部能力：`Type() string` 报类型名、`Version() uint32` 报格式版本、`New`/`NewUsing` 从文档造段、`Open`/`OpenUsing` 从文件打开段、`Merge`/`MergeUsing` 合并段。主仓的 `init()` 一口气注册了七个实现—— zapv17 到 zapv11，其中 `RegisterSegmentPlugin(&zapv17.ZapPlugin{}, true)` 的 `true` 表示 zapv17 是默认插件。注册表是两级 map：`supportedSegmentPlugins[类型][版本]`。

这个结构决定了「落盘」这件事有两层：**逻辑层**由主仓管（何时写、写进哪个 bolt bucket、记录哪个类型与版本），**物理层**由 zapx 插件管（`.zap` 文件内部字典区、倒排区、stored 区怎么排）。主仓从不打开 `.zap` 文件去读某个 term 的 postings——它只把文件路径交给 `segPlugin.OpenUsing`，拿回一个实现了 `segment.Segment` 接口的对象。查询侧的 `Dictionary(field)`、`Cardinality()`、`DictionaryIterator` 都是这个接口上的方法；字典的 FST 结构与 postings 的差分编码藏在 zapx 里。

### 两条独立的持久化产物

Scorch 的持久化产生两类文件，职责不同。一类是 `%012x.zap` 文件（`zapFileName(epoch)` 用 `fmt.Sprintf("%012x.zap", epoch)` 生成，参数是段 id），里面是段的实际内容——词项字典、倒排表、stored 字段。另一类是 `root.bolt`，里面是按快照 epoch 组织的谱系：每个快照一个 bucket，记录它引用了哪些段文件、每个段的删除位图、字段统计、以及段类型与版本。

为什么要分两份？因为段是不可变的、可以被多个快照共享，而快照是会变的。把谱系单独放进 bolt，可以用一个事务把「新快照引用了哪些文件」原子地记下来；段文件本身写一次就不再改。回滚时可以只切谱系不动段文件——这正是 f13 回滚机制的物理基础。

<figure class="wiki-viz" data-viz="bleve-zap-file-bolt-layout" data-kind="array-segments" data-title="root.bolt 的快照桶与 .zap 段文件：谱系与段内容分开存放"></figure>

### 持久化路径：从内存段到磁盘文件

`persister.go` 的 `persistSnapshotDirect` 是主路径。它先 `s.rootBolt.Begin(true)` 开一个写事务，`defer` 里出错就 `Rollback`。然后调 `prepareBoltSnapshot(snapshot, tx, s.path, s.segPlugin, nil)`：这个函数在 bolt 事务里创建 `snapshots` bucket，按 `snapshot.epoch` 建子 bucket，写入 meta（段类型、段版本、writer id、时间戳）、internal 值与每个段的记录。

对每个段，`prepareBoltSnapshot` 按类型分派：已经是 `segment.PersistedSegment` 的段调用 `copyToDirectory(segPath, d)` 拷贝（或跳过），文件名写进 `BoltPathKey`；还是 `segment.UnpersistedSegment` 的段调用 `persistToDirectory(seg, d, path)`，其中 `path = filepath.Join(path, zapFileName(segmentSnapshot.id))`。`persistToDirectory` 在没有外部 `Directory` 时直接 `seg.Persist(path)`，有的话走 `io.WriterTo` / `PersistToWriter` 写到回调提供的 writer。无论哪条路，**真正把字典与 postings 编码进文件的是段自己**，主仓只负责给出路径与 writer。写完后把文件名记进 `newSegmentPaths` 与 bolt 的 `BoltPathKey`。

段的删除位图单独写：若 `segmentSnapshot.deleted != nil`，用 `roaring.Bitmap.WriteTo` 序列化成字节，写进段的 bucket 的 `BoltDeletedKey`。字段统计用 `json.Marshal(stats.Fetch())` 写进 `BoltStatsKey`，更新字段信息写进 `BoltUpdatedFieldsKey`。这些元数据与段文件分离，意味着删除不改变 `.zap` 文件——删除只改 bolt 里的位图。

### 写盘与换根是两步

`persistSnapshotDirect` 写完 bolt 记录后，若 `newSegmentPaths` 非空，它并不直接提交，而是对每个新路径调 `s.segPlugin.OpenUsing(path, s.segmentConfig)` 把刚写的文件重新打开成一个 `segment.Segment`，封进 `persistIntroduction{persisted: newSegments, applied: ...}`，通过 `s.persists` 通道交给引入器。引入器的 `introducePersist` 把这些文件段替换进新快照（带 `mmaped: 1`），换根、推进 epoch、`close(applied)`。持久化器等 `<-persist.applied` 后才 `tx.Commit()` 和 `s.rootBolt.Sync()`。

这个顺序很讲究：**先把段文件换成 mmap 段并发布新根，再提交 bolt 事务**。这样内存里的段引用计数能被正确转移——引入器换根时老快照 `DecRef`，而文件段已经被新根持有。若换成先提交 bolt 再换根，中间窗口里 bolt 记录了文件但根还引用着内存段，重启后状态与运行时不一致。`Sync()` 最后调用，保证 bolt 的写真正落盘。

### 加载路径：按记录的版本的找回插件

重启时 `loadFromBolt` 打开 `root.bolt`，从 `snapshots` bucket 的 cursor 用 `c.Last()` 从最新的 epoch 往回走。对每个 epoch，先 `decodeUvarintAscending(k)` 解析出 epoch，再 `snapshots.GetBucket(k)` 取快照 bucket。每个快照交给 `loadSnapshot(snapshot)`。

`loadSnapshot` 的第一步是读 meta bucket：从 `BoltMetaDataSegmentTypeKey` 取段类型字符串、从 `BoltMetaDataSegmentVersionKey` 取 4 字节大端版本号，然后 `s.loadSegmentPlugin(string(segmentType), segmentVersion)`。后者调 `chooseSegmentPlugin` 在两级注册表里按类型+版本查——查不到就返回 `unsupported version ... for segment type` 或 `unsupported segment type`，`loadSnapshot` 把这个错误包装成 `unable to load correct segment wrapper` 并返回，调用方 `loadFromBolt` 会 `AddEligibleForRemoval(snapshotEpoch)` 跳过这个快照，继续试更老的一个。这就是「版本不匹配怎么拒绝」的完整分支：不崩溃、不猜版本，而是换历史快照。

<figure class="wiki-viz" data-viz="bleve-zap-load-verify-flow" data-kind="flow-chart" data-title="从 bolt 加载快照：meta 校验、插件查找与坏快照跳过分支"></figure>

### mmap 只在打开时发生

`loadSegment` 从段的 bucket 里读 `BoltPathKey` 得到文件名，拼成 `s.path + 分隔符 + pathBytes`，再 `s.segPlugin.OpenUsing(segmentPath, s.segmentConfig)`。这个 `OpenUsing` 由 zapx 插件实现——它把 `.zap` 文件映射进内存（mmap），构造出可以直接查询的段对象。主仓看不到映射细节，只知道拿回了一个 `segment.Segment`。随后读回删除位图（`roaring.Bitmap.ReadFrom`）、字段统计（`json.Unmarshal`）、更新字段信息，组装成 `SegmentSnapshot`。注意加载出的 `SegmentSnapshot` 没有设 `mmaped` 标志——它保持 0，`mmaped` 只在 `introducePersist` 和 `introduceMerge` 里把刚打开的段换进根时设为 1，用来把这次加载的元数据成本计入查询 IO 统计。

### 字典从读者侧看是什么

查询侧从不直接读 `.zap` 文件。`IndexSnapshot.newIndexSnapshotFieldDict(field)` 并发地对每个段调 `s.segment.Dictionary(field)`，拿回 `segment.TermDictionary` 接口，再按需要生成 `DictionaryIterator` 或做随机查找 `dict.Cardinality()`。也就是说，主仓眼里的「字典」是一个可以按字段取、能迭代、能报基数的对象；字典内部是不是 FST、前缀压不压缩、根节点怎么定位，全在 zapx 模块内。这一页的读者若想深挖字典字节布局，得去 `github.com/blevesearch/zapx/v17` 源码——本仓不含这部分。

## 数据结构长什么样

### root.bolt 的桶层级

`root.bolt` 的结构是三层：`snapshots`（bucket）→ 按 epoch 编码的 key → 快照 bucket。快照 bucket 里有 `meta` 子 bucket（存 `segmentType`、`segmentVersion`、`fileWriterID`、`timeStamp`）、`internal` 子 bucket（存的 internal 键值），以及每个段一个以段 id 的 uvarint 编码为 key 的子 bucket。段 bucket 里有 `path`（文件名）、`deleted`（roaring 字节）、`stats`（JSON）、`updatedFields`（JSON）。`util` 包提供这些 key 常量与 `encodeUvarintAscending`/`decodeUvarintAscending` 编解码。

这个布局让「恢复某个快照」成为一次有序遍历：从最新 epoch 往回，每个 epoch 的桶自包含——段文件列表、删除位图、字段统计都在里面。坏一个 epoch 不影响更老的 epoch。

### SegmentPlugin 注册表

`supportedSegmentPlugins` 是 `map[string]map[uint32]SegmentPlugin`：`zap` 类型下有版本 11 到 17 七个实例。`SupportedSegmentTypes()` 与 `SupportedSegmentTypeVersions(typ)` 把已注册项列出来，用于错误信息与诊断。`defaultSegmentPlugin` 单独保存默认实例——`NewUsing` 不显式指定类型时走它。`chooseSegmentPlugin` 先查类型 map：类型不存在报 `unsupported segment type: %s, supported: %v`；类型存在但版本不在 map 里报 `unsupported version %d for segment type: %s, supported: %v`。两级查找的错误信息都带「当前支持什么」，这是注册表式插件常见的可诊断性设计。

### persistIntroduction 载荷

`persistIntroduction` 只有两个字段：`persisted map[uint64]segment.Segment`（段 id 到打开后的文件段）与 `applied notificationChan`。持久化器把新打开的文件段塞进 map，投进 `s.persists` 通道；引入器的 `introducePersist` 在换根时按段 id 查这个 map，把内存段替换成文件段。字段少意味着这一路的语义很窄——只做「内存段换文件段」这一件事，不处理新增、删除或合并（那三类走 `introductions` 与 `merges` 通道）。

### 段 id 与文件名的对应

`zapFileName(epoch uint64)` 用 `%012x` 格式把段 id 变成 12 位十六进制文件名，例如段 id 2 对应 `000000000002.zap`。参数名叫 `epoch`，但实际传的是 `segmentSnapshot.id`——这是历史上留下的命名，读代码时别被误导成快照 epoch。段 id 来自 `scorch.go` 的 `nextSegmentID` 自增，与快照 epoch 是两套编号。同一段被多个快照引用时文件名不变，这正是「不可变段可共享」的物理体现。若一次批量写只产生删除而没有新文档，`newSegment` 为 nil，也就没有新段 id 与文件名——这类快照只更新 bolt 谱系里的删除位图。

### 时间戳与快照保留

`prepareBoltSnapshot` 在 meta bucket 里写 `BoltMetaDataTimeStamp`，值为 `time.Now().MarshalText()`。这个时间戳不是给恢复排序用的——排序靠 uvarint 编码的 epoch key——而是给「保留多少个快照」的策略用的：按时间分布挑选要保留的历史快照，比按连续 epoch 挑选更能覆盖长时间窗口。保留策略由 `numSnapshotsToKeep` 与 `rollbackSamplingInterval` 控制，清理时从最老的开始删，但已经被标记为可回滚检查点的快照除外。时间戳因此是「哪些历史点值得留」的输入，而不是「哪个快照最新」的判据。

### 两类段的接口分野

`segment.PersistedSegment` 有 `Path()` 方法，表示已经在磁盘上；`segment.UnpersistedSegment` 有 `Persist(path)` 方法，表示可以写到磁盘。`prepareBoltSnapshot` 用类型断言区分两者：前者只把已有文件路径记进 bolt（必要时 `copyToDirectory` 拷到目标目录），后者才真正写盘。这个分野让 persist 过程幂等——已经落盘的段不会被重复写，只是被新的快照谱系再次引用。

## 怎么实现的

### 第一步：持久化器选定要写的快照

`persisterLoop` 在 `s.persists` 之外还有自己的 epoch 等待逻辑：它通过 `s.persisterNotifier` 注册 `epochWatcher`，等引入器确认某个 epoch 已经稳定，才把对应的快照当作持久化目标。这避免了「正在被引入器改动的快照」被写盘。`persistSnapshot` 先尝试 `persistSnapshotMaybeMerge`（有机会先合并内存段），否则走 `persistSnapshotDirect`。合并分支最终也汇入 `persistSnapshotDirect`，所以写盘的记录格式是统一的。

### 第二步：开 bolt 写事务，建快照桶

`persistSnapshotDirect` 用 `s.rootBolt.Begin(true)` 开写事务。`prepareBoltSnapshot` 在其中 `CreateBucketIfNotExists(util.BoltSnapshotsBucket)`，再按 `encodeUvarintAscending(nil, snapshot.epoch)` 建快照桶。uvarint 的字典序与数值序一致，所以 bolt 里按 key 升序排列就是按 epoch 升序排列；加载时 `c.Last()` 拿到的就是最新 epoch。

### 第三步：写 meta——类型、版本、writer、时间戳

快照桶下建 `meta` 子桶，依次写 `BoltMetaDataSegmentTypeKey`（`[]byte(segPlugin.Type())`）、`BoltMetaDataSegmentVersionKey`（`binary.BigEndian.PutUint32` 编码的 `segPlugin.Version()`）、`BoltMetaDataFileWriterIDKey`（`util.NewFileWriter(root.bolt 路径)` 返回的 writer id）、`BoltMetaDataTimeStamp`（`time.Now().MarshalText()`）。这四个值决定了重启时能不能找回正确的段实现：类型+版本选插件，writer id 让 bolt 内的值能被正确读取，时间戳用于按时间分布保留快照而非连续 epoch。

### 第四步：写 internal 值

遍历 `snapshot.internal`，逐个 `internalBucket.Put([]byte(k), v, writer)`。若 `snapshot.parent != nil`，额外把 `TotBytesWrittenAtIndexTime` 统计写进 `util.TotBytesWrittenKey`（小端 8 字节）。internal 是快照携带的键值状态（如训练完成标记），必须与段文件一起原子记录，否则重启后段在但状态不对。

### 第五步：逐段写盘并记录路径

遍历 `snapshot.segment`，按段 id 编码建段桶。类型断言：`PersistedSegment` 走 `copyToDirectory`（若有外部 Directory 就拷到 `store/<basename>`，否则跳过），记 `BoltPathKey` 为文件名；`UnpersistedSegment` 走 `persistToDirectory(seg, d, path)`，path 是 `filepath.Join(path, zapFileName(seg.id))`，写完后 `newSegmentPaths[seg.id] = path`，同样记 `BoltPathKey`。任何一步出错都带着段/路径信息返回，外层 `defer` 触发 `Rollback`。

### 第六步：写删除位图与统计

若段有 `deleted` 位图，`roaringBuf` 收 `deleted.WriteTo` 的字节，写进 `BoltDeletedKey`。字段统计用 `json.Marshal(segmentSnapshot.stats.Fetch())` 写进 `BoltStatsKey`。更新字段信息写进 `BoltUpdatedFieldsKey`。段 writer id（若段实现 `SegmentWithCallbacks`）收集到 `segmentWriterIDs`，排序后写进 meta 桶的 `BoltSegmentWriterIDsKey`——这些 id 让备份/文件复制时知道哪些段文件由同一个 writer 管理。

### 第七步：重新打开新段并投递 persistIntroduction

若 `newSegmentPaths` 非空，对每个 `(segmentID, path)` 调 `s.segPlugin.OpenUsing(path, s.segmentConfig)` 把刚写的文件打开成段。这里用了一个 `defer`：任何打开但没被换进新根的段都要 `Close()`，避免句柄泄漏。打开的段放进 `persisted map[uint64]segment.Segment`，封进 `persistIntroduction`，通过 `select` 投进 `s.persists`（同时监听 `s.closeCh` 以响应关闭）。然后阻塞 `<-persist.applied`，等引入器完成换根。

### 第八步：引入器换根，bolt 提交并 Sync

引入器的 `introducePersist` 在写锁下取当前根、`AddRef`、分配 `nextSnapshotEpoch` 并自增，构造新快照时遍历老段：若段 id 在 `persist.persisted` 里，就用文件段替换，设 `mmaped: 1`、`deleted` 沿用老快照的位图，其余字段照抄；否则 `AddRef` 原段保留。`offsets` 逐项复制。换根后 `close(persist.applied)`。持久化器醒来后 `tx.Commit()`、`s.rootBolt.Sync()`，最后在 `rootLock` 下从 `ineligibleForRemoval` 里删掉这批文件名，允许后续清理旧文件。

### 第九步：重启时从最新 epoch 往回试

`loadFromBolt` 用 `s.rootBolt.View` 开只读事务，取 `snapshots` bucket，cursor 从 `c.Last()` 往 `c.Prev()` 走。第一个成功加载的快照成为根（`foundRoot` 标记），更老的快照全部 `AddEligibleForRemoval`。若某个 epoch 的 key 解析失败、bucket 缺失、或 `loadSnapshot` 返回错误，都打日志并跳过，继续试下一个。这个「从新往旧试，第一个成功即用」的恢复策略意味着**最新一次持久化可能失败并回退到更早的快照**——已确认写入可能丢失（与 f13 的回滚语义一致）。

### 第十步：loadSnapshot 的版本校验分支

`loadSnapshot` 先读 meta bucket，缺失直接 `meta-data bucket missing`。然后读段类型与版本：任一读取失败分别报 `segment type missing` / `segment version missing`。版本用 `binary.BigEndian.Uint32` 还原。`s.loadSegmentPlugin(type, version)` 内部 `chooseSegmentPlugin` 查两级注册表：版本不在表里报 `unsupported version %d for segment type: %s`。任何一步失败都先 `rv.DecRef()` 再返回错误——避免半成品快照泄漏引用。这一步是整个加载路径的「校验闸门」：段格式版本对不上就拒绝这个快照，不去猜、不去做兼容转换。

### 第十一步：loadSegment 重建段对象

版本校验通过后，`loadSnapshot` 遍历快照 bucket 的子 bucket：`internal` 桶逐项填进 `rv.internal`；其他桶当段桶交给 `s.loadSegment`。`loadSegment` 读 `BoltPathKey` 拼出文件路径，`s.segPlugin.OpenUsing(segmentPath, s.segmentConfig)` 打开——这一步由对应版本的 zapx 插件把文件映射成可查询的段。随后读 `BoltDeletedKey` 还原 roaring 位图、`BoltStatsKey` 还原 `fieldStats`、`BoltUpdatedFieldsKey` 还原更新字段信息。每个子 bucket 被识别后累加 `running` 到 `rv.offsets`，重建段内文档号到全局文档号的偏移。任何读取失败都先 `seg.Close()` 再返回错误。

### 第十二步：加载完成后段即可查询，mmap 成本计入统计

加载出的 `IndexSnapshot` 被设为根后，查询侧通过 `newIndexSnapshotFieldDict` 并发调各段的 `Dictionary(field)`。`SegmentSnapshot` 的 `mmaped` 标志在 `snapshot_index.go` 里被检查：若刚 `Open()` 过（近期 mmap），`CompareAndSwapUint32(&s.mmaped, 1, 0)` 把加载成本计进 IO 统计，后续查询不再重复计。这一步把「mmap 一次、多次查询复用」的成本模型落地——段文件映射是加载时的一次性动作，不是每次查询都做。

### 第十三步：写盘失败的异步错误通道

持久化路径上的任何失败都不会静默。`persisterLoop` 里 `persistSnapshot` 返回错误后，先给每个 `rootPersisted` channel 送错并关闭，再 `fireAsyncError(NewScorchError(persister, fmt.Sprintf("got err persisting snapshot: %v", err), ErrPersist))`，把回调收进 `unpersistedCallbacks` 等下次重试，并累加 `TotPersistLoopErr`。`ErrPersist`、`ErrCleanup`、`ErrAsyncPanic` 是三个 ScorchErrorType 常量——引入器的 panic、持久化的失败、清理的失败都走同一个 `onAsyncError` 回调。调用方若注册了这个回调，就能在磁盘写满、文件损坏、段格式打不开等问题出现时收到通知；没注册就只能从 `Stats()` 里翻计数器。这条通道与 `persistedCallback` 是互补的：前者报坏消息，后者报好消息，覆盖「成功、失败、崩溃」三种结局。

### 第十四步：持久化小憩与磁盘段数

`persisterLoop` 不会一有新 epoch 就立刻写盘。每轮它调 `diskFileStats(nil)` 数磁盘上的段文件数，若少于 `po.PersisterNapUnderNumFiles` 且 `po.PersisterNapTimeMSec > 0` 且没有事件阻塞，就 `time.After` 小憩一会儿——`pausePersisterForMergerCatchUp` 同时检查 `notifyMergeWatchers`，把已经追上持久化水位的 watcher 先放行。这段逻辑让内存段攒到一定数量再一次合并落盘：段文件少时少写几次盘，写放大更低；段文件多时立刻持久化，避免内存无限涨。因此 f12 的「落盘」不是一个固定周期的动作，而是由段数、合并进度与 epoch 水位共同驱动的调度结果。

<figure class="wiki-viz" data-viz="bleve-zap-plugin-struct" data-kind="struct-layout" data-title="SegmentPlugin 接口与 zapv11–v17 两级注册表：主仓只依赖这层窄接口"></figure>

## 一次操作里数据怎么变

设想内存里有一个段 `S5`（段 id=5），当前快照 epoch=10 引用它。持久化器选中这个快照：开 bolt 写事务，建 `snapshots/10` 桶，写 meta（type=`zap`、version=`17`、writer id、时间戳），把 `S5` 当作 `UnpersistedSegment` 走 `persistToDirectory` 写到 `000000000005.zap`，在段桶里记 path、删除位图 `{3,7}`、字段统计。`newSegmentPaths[5]` 记录这个路径。

接着 `OpenUsing` 把文件重新打开成 `PersistedSegment`，投进 `s.persists`。引入器换根到 epoch=11，新根里 id=5 的段换成文件段、`mmaped: 1`、删除位图仍是 `{3,7}`。持久化器等 `applied` 后 `Commit` + `Sync`。此刻磁盘上有两个文件：`root.bolt`（含 epoch=10 与 11 的谱系）和 `000000000005.zap`（段内容）。

重启后 `loadFromBolt` 从 `c.Last()` 取到 epoch=11 的桶，`loadSnapshot` 读 meta 得 type=`zap` version=`17`，`chooseSegmentPlugin("zap", 17)` 找到默认插件，`loadSegment` 打开 `.zap` 文件、还原删除位图 `{3,7}`。若某个版本被升级到 18 而代码只注册到 17，`chooseSegmentPlugin` 返回错误，`loadFromBolt` 跳过 epoch=11 试 epoch=10——若 10 也写的是 17 就成功，否则继续往回。

| 时刻 | 磁盘文件 | bolt 中的快照 | 内存根 |
|---|---|---|---|
| 持久化前 | 无 `.zap` | 无 epoch=10 记录 | 引用内存段 `S5` |
| 写文件后、提交前 | `000000000005.zap` | 事务未提交 | 仍引用 `S5` |
| 换根后、提交前 | `.zap` 存在 | 事务未提交 | 引用文件段 `mmaped:1` |
| Commit+Sync 后 | `.zap` + `root.bolt` | 有 epoch=11 | 引用文件段 |
| 重启加载后 | 不变 | 读到 epoch=11 | 由 `OpenUsing` 重建段 |

### 已落盘段不会被重复写

若快照里的段已经是 `PersistedSegment`，`prepareBoltSnapshot` 只把它记进新快照的谱系（必要时 `copyToDirectory`），不会重写 `.zap`。这意味着「持久化一个只改了删除位图的快照」只写 bolt，不写段文件——删除不碰段内容。这是 scorch 删除操作轻量的物理原因。

### 纯 internal 更新的快照不换段

若 `newSegmentPaths` 为空（没有新段需要落盘，只是 internal 值变了或只有删除），`persistSnapshotDirect` 跳过 `persistIntroduction` 那一步，直接 `Commit` + `Sync`。因为 bolt 的快照桶已经记录了新状态，不需要换根里的段引用。这解释了 `persistSnapshotDirect` 里那段注释：只有持久化了 1 个以上段才需要换根。

### 写盘失败时 bolt 回滚

`persistSnapshotDirect` 的 `defer` 在 `err != nil` 时 `tx.Rollback()`。若某个段写盘失败，`prepareBoltSnapshot` 返回错误，bolt 事务回滚，`.zap` 文件可能已经写了一部分——这些孤儿文件由后续的清理逻辑（`ineligibleForRemoval` 机制，见 f13）处理，不会被误认为有效快照。段文件的写入与 bolt 谱系的提交不是同一个事务——这是 scorch 与「写 ahead 日志再改页」的主核最大的区别。

## 关键取舍

### 取舍一：段内容交给插件，主仓只管时机与谱系

好处是段格式能独立演进（v11 到 v17 并存），主仓不碰字节布局；代价是主仓无法对段内容做细粒度优化或校验——它信任插件的 `Persist`/`OpenUsing`。版本不匹配时的唯一手段是拒绝这个快照、退回历史版本，而不是格式转换。

### 取舍二：段文件与谱系分离，换回滚的灵活性

`.zap` 不可变、`root.bolt` 可变，让「回滚」变成切换谱系而不是删除文件。好处是回滚轻量、并发快照能共享段文件；代价是有两份状态要保持一致，写盘顺序（先换段再提交 bolt）必须严格遵守，否则重启后状态错配。

### 取舍三：从新往旧试恢复，换恢复的容错

坏一个快照不致命——跳过它试更老的。好处是部分写盘失败不会让整个索引打不开；代价是可能丢失最后一次持久化的写入。这是「可用性优先于持久性」的明确选择，调用方若要求不丢必须自己配持久化回调（`persistedCallback`）。

### 取舍四：按类型+版本两级选插件，换格式共存的成本

`map[类型][版本]` 让七个 zapx 版本同时可用，老段用老插件读、新段用新插件写。代价是注册表必须随 import 副作用初始化，漏 import 就运行时报 `unsupported segment type`——和 KV 后端、分析器的注册式插件是同一种取舍。

## 边界与常见误解

**误解一：以为主仓实现了 zap 字典的 FST 压缩。** 没有。字典与 postings 的字节编码在 `github.com/blevesearch/zapx` 各版本模块里，主仓只通过 `SegmentPlugin` 接口调用它们。

**误解二：以为 `zapFileName` 的参数是快照 epoch。** 参数名叫 `epoch`，但实际传的是段 id（`segmentSnapshot.id`），来自 `nextSegmentID` 自增，与快照 epoch 是两套编号。

**误解三：以为段文件删除位图写在 `.zap` 里。** 写在 `root.bolt` 的段 bucket 的 `BoltDeletedKey` 里。删除不改段文件。

**误解四：以为持久化是先提交 bolt 再换段。** 相反：先 `OpenUsing` 新段、投进 `persists` 让引入器换根，等 `applied` 后才 `Commit` + `Sync`。

**误解五：以为重启一定恢复到最新 epoch。** 不一定。`loadFromBolt` 从新往旧试，第一个加载成功的才成为根；版本不匹配或 bucket 损坏的快照会被跳过。

**误解六：以为 mmap 发生在每次查询。** 不是。`OpenUsing` 在加载或持久化换根时映射一次，`mmaped` 标志只用于把这次加载成本计入查询 IO 统计，后续查询复用映射。

**误解七：以为所有持久化都要换根。** 只有 `newSegmentPaths` 非空时才投 `persistIntroduction`；纯 internal 更新或只改删除的快照只写 bolt。

**误解八：以为 `PersistedSegment` 会被重复写盘。** 不会。它只被记进新快照谱系（必要时 `copyToDirectory` 拷贝），写盘只发生在 `UnpersistedSegment` 上。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `index/scorch/segment_plugin.go` | `SegmentPlugin` | 主仓对段实现要求的窄接口：造段/开段/合并/类型版本 |
| `index/scorch/segment_plugin.go` | `chooseSegmentPlugin` | 按类型+版本两级查注册表，找不到就拒绝 |
| `index/scorch/persister.go` | `prepareBoltSnapshot` | 在 bolt 事务里写快照 meta、段路径、删除位图与统计 |
| `index/scorch/persister.go` | `persistToDirectory` | 把内存段写成 `.zap` 文件（委托给段的 Persist） |
| `index/scorch/persister.go` | `zapFileName` | 段 id 到 `%012x.zap` 文件名的映射 |
| `index/scorch/persister.go` | `loadSnapshot` / `loadSegment` | 重启时校验版本、打开段、还原位图与统计 |
| `index/scorch/introducer.go` | `introducePersist` | 把文件段换进新根、设 mmaped、推进 epoch |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：`index/scorch/persister.go` 与 `segment_plugin.go` 的全部符号出处。
- [zapx 段格式实现](https://github.com/blevesearch/zapx)：字典 FST、postings 差分编码与 `.zap` 字节布局的所在（v11 到 v17，不在本仓）。
- [scorch_segment_api 段契约](https://github.com/blevesearch/scorch_segment_api)：`Segment`、`PersistedSegment`、`UnpersistedSegment`、`TermDictionary` 的接口定义。
- [bbolt 事务文档](https://pkg.go.dev/go.etcd.io/bbolt)：`root.bolt` 写事务、bucket 与 cursor 的语义。

## 与主核 / AI 的关系

主核（`engine/db/`）把页修改先写进 WAL，提交点由日志记录，恢复时按 LSN 重放——数据与日志是一体的、崩溃后能精确重放到提交点。Scorch 把段文件内容与「哪个快照引用它」的谱系分成两份，写段文件与提交 bolt 不是同一个事务，恢复时「从新往旧试，第一个成功即用」。结果是可用性高（部分失败仍能打开）但持久性弱（最后一次持久化可能丢失）。这个对照说明：**「不可变文件 + 单独谱系」适合读多写少、可容忍少量丢失的检索索引；要求不丢写就得自持日志**。

对 agent 记忆系统的三条启示：其一，**把格式版本写进元数据并按版本找回实现**，是长期索引能跨版本升级的关键——Bleve 的 `map[类型][版本]` 注册表让 v11 到 v17 老段都能读。其二，**不可变内容 + 可变谱系**让回滚、共享与并发读变简单，代价是两份状态要严格按顺序提交。其三，**明确标注能力边界**——主仓不实现字典编码就不假装实现，只守好插件接口与版本校验；给 agent 设计模块时，同样要写清「哪部分在依赖里、本模块只负责什么」，否则文档会诱导读者去找不存在的机制。
