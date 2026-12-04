---
project: bleve
feature: kvstore
title: KV 后端与批写语义
page_type: feature
schema_version: 1
refs:
  - path: index/upsidedown/store/boltdb/store.go
    symbols: [Store, New, Compact, CompactWithBatchSize]
  - path: index/upsidedown/store/boltdb/writer.go
    symbols: [Writer, NewBatchEx, ExecuteBatch]
  - path: index/upsidedown/store/moss/store.go
    symbols: [Store, New, LowerLevelStore, Collection]
  - path: index/upsidedown/store/gtreap/store.go
    symbols: [Store, New, itemCompare]
  - path: index/upsidedown/store/gtreap/iterator.go
    symbols: [Iterator, Seek, Next]
---
## 一句话职责

给旧代索引提供「同一个小接口、三种落点」的键值后端：boltdb 落单文件 B+ 树、moss 走 LSM 式内存批 + 可选下层持久化、gtreap 是纯内存写时复制的平衡树，三者都必须兑现同一套批写与迭代语义。

## 机制是什么

后端契约来自外部模块 `upsidedown_store_api`，核心是四个概念：`KVStore`（`Reader`/`Writer`/`Close`/`Stats`）、`KVReader`（`Get`/`MultiGet`/`PrefixIterator`/`RangeIterator`/`Close`）、`KVWriter`（`NewBatch`/`NewBatchEx`/`ExecuteBatch`/`Close`）、`KVBatch`（`Set`/`Delete`/`Merge`/`Close`）。索引层只认这套接口，一行代码都不含具体后端。

`NewBatchEx` 是这个契约里最有意思的部分。它接收 `store.KVBatchOptions{TotalBytes, NumSets, NumDeletes, NumMerges}`，返回 `([]byte, store.KVBatch, error)`——第一项是一块**由后端预先分配好的缓冲**，调用方（`UpsideDownCouch.batchRows`）把每行的键和值直接写进去，再拿去 `wb.Set(buf[:keySize], buf[keySize:keySize+valSize])`。这样「一次批写」只有一次分配，而三个后端可以各自决定怎么实现这块缓冲：boltdb 用 `db.Batch` 的内存批、moss 用它的 `Batch`、gtreap 用普通切片。

`Merge` 是第三个动作，专为「词典计数」准备：它表达「把旧值与增量合并」，而不是覆盖。三个后端对它的处理差异直接体现了各自的语义强度——boltdb 把它实现成一次读-合并-写（在同一个 `db.Batch` 事务里，因而原子）、moss 用它自己的 `MergeOperator`、gtreap 直接读旧值算出新值写回（**没有事务，因为纯内存**）。

三种后端的分工很清楚：
- **boltdb** 是唯一「开箱即用的持久化」后端。路径必填（空路径直接 `os.ErrInvalid`），bucket 名默认 `bleve`，支持 `nosync`（用完整性换速度，注释明确说只适合「从零重建索引」）、`fillPercent`、`read_only`、`initialMmapSize`。
- **moss** 是 LSM 风格的内存批后端，配置链是三层覆盖：`moss.DefaultCollectionOptions` 打底 → `RegistryCollectionOptions[name]` 覆盖 → `config["mossCollectionOptions"]` 再覆盖。它强制 `DeferredSort = true`，并且可以把「下层存储」做成另一个 `KVStore`（`mossLowerLevelStoreName`），从而变成「内存 LSM + 磁盘后端」的两级结构。
- **gtreap** 是纯内存、写时复制的 treap。它的 `New` 要求 `config["path"]` 必须存在且**必须为空**——传非空路径直接 `os.ErrInvalid`。读侧 `Reader()` 只加锁取一次树指针就放锁，这就是写时复制的收益：读快照零成本、无锁迭代。

## 怎么实现的

`boltdb` 的 `New` 是一条配置解析链：`path` 必填 → `bucket`（默认 `bleve`）→ `nosync` → `fillPercent`（默认 `bolt.DefaultFillPercent`）→ `read_only` → `initialMmapSize`（接受 `int` 与 `float64` 两种类型，因为 JSON 解析出来的是 float64）→ `bolt.Open` → 非只读时建 bucket。注意 `read_only` 时**不建 bucket**，因为 bolt 只读事务不能创建。

`boltdb` 的两个额外能力值得记：`CompactWithBatchSize` 与 `Compact`。它们解决的是一条已知缺陷（源码注释直接引用 issue #374）：词典行计数归零后会留下 `d` 前缀、值为单个 `{0}` 字节的垃圾行。`CompactWithBatchSize` 用 cursor `Seek([]byte("d"))` 然后逐条检查 `bytes.Equal(v, []byte{0})`，命中就 `c.Delete()`，每批最多删 `batchSize` 条，循环到某批删了 0 条为止。`Compact` 只是用默认批量 100 调它。

`Reader()` 每次开一个只读 bolt 事务并返回包装了 `*bolt.Tx` 与 bucket 的 `Reader`；`Writer()` 返回无状态 `Writer`，真正的写在 `ExecuteBatch` 里 `db.Batch(...)`。`db.Batch` 是 bolt 的「多事务合批」入口——并发调用会被合并成一个事务，这是 boltdb 后端能在批量写场景下吞吐不塌的关键。

`moss` 的 `New` 展示了三级配置覆盖 + 下层存储注入。它先把 `moss.DefaultCollectionOptions` 拷一份（注释标了 `// Copy.` 提醒这是值拷贝），若给了 `mossCollectionOptionsName` 就从 `RegistryCollectionOptions` 换一份，再把 `config["mossCollectionOptions"]` 反序列化覆盖上去；强制 `MergeOperator = mo`、`DeferredSort = true`。然后判断下层存储：**只有当 `LowerLevelInit` 与 `LowerLevelUpdate` 都为空且给了 `mossLowerLevelStoreName`** 时才调 `initLowerLevelStore` 装配一个真正持久化的下层，否则 `llstore` 保持 nil（纯内存 LSM）。最后 `moss.NewCollection` + `Start()`。`LowerLevelStore()` 与 `Collection()` 两个访问器把这两层暴露出来，便于上层做诊断与直接操作。

`gtreap` 的实现极简但有一个精妙处：`Iterator` 是**用 goroutine + 通道实现的异步遍历**。`restart(start)` 起一个 goroutine 跑 `t.VisitAscend(start, ...)`，每取到一个 item 就试着推进 `nextCh`（带缓冲 1），同时 select `cancelCh`；`Next()` 只是从 `nextCh` 收一个。这样「上层按需推进」与「树的中序遍历」被解耦，遍历可以被 `Close()` 通过关 `cancelCh` 立刻中止，不必等整棵树走完。

`Iterator.Seek` 处理前缀游标的边界：若给了 `start` 且 `k < start` 就抬到 `start`；若给了 `prefix` 且 `k` 不在前缀内，小于前缀就跳到前缀首，大于前缀就**算出「前缀的下一个前缀」**（从末尾往前找第一个 `< 0xff` 的字节，加一，截断到该位置），跳到那个位置——这等价于「越过整个前缀区间」。

## 关键取舍

**源码事实：** boltdb 的 `nosync` 配置项注释原文是「用完整性换速度，适合从零重建索引时使用」。**源码事实：** `Compact`/`CompactWithBatchSize` 的存在理由写在注释里——github issue #374，词典计数归零后留下 `{0}` 值的垃圾行。**源码事实：** gtreap 的 `New` 在 `path != ""` 时返回 `os.ErrInvalid`，即它拒绝任何路径配置。**源码事实：** moss 强制 `DeferredSort = true`，且只有当两个 LowerLevel 回调都为空时才自行装配下层存储。**源码事实：** `NewBatchEx` 返回 `([]byte, KVBatch, error)`，第一项是后端分配的写入缓冲。**源码事实：** gtreap 的 `Iterator` 用一个 goroutine 做 `VisitAscend` 并通过 `cancelCh` 支持中途取消。

**架构推论：** 「一个接口三种后端」让索引格式与存储介质解耦，但也意味着**最弱后端的语义就是系统的语义下限**：gtreap 没有持久化、没有批事务，所以 upsidedown 在它上面跑就不具备崩溃安全性。

**架构推论：** `Merge` 语义无法在弱后端上无代价实现，所以它成了「后端能力探针」——凡是需要原子增量的功能，都得先确认后端支持。

**架构推论：** moss 的两级结构是「内存 LSM 当作写缓冲、任意 KVStore 当作持久层」的通用组合，这种可插拔的层级把一个后端变成「加速器」而不是替代品。

**架构推论：** gtreap 的写时复制 + 无锁读是纯内存场景的最优解，代价是每次写都复制路径上的节点，写放大随树高增长。

**而有一处主核明显更强：写前日志与批原子性。** 主核 `engine/db/` 的 `wal/` 层保证任何页修改前先追加日志，恢复时按 LSN 重放，且批量写在一个事务里要么全成要么全败；Bleve 把「有没有原子批」这件事交给后端，boltdb 有、gtreap 没有、moss 介于两者之间，索引层无法给出统一的崩溃语义承诺。

## 源码落点

| 路径 | 符号 | 作用 |
|---|---|---|
| `index/upsidedown/store/boltdb/store.go` | `Store` | bolt 后端：路径/bucket/nosync/fillPercent/mmap |
| `index/upsidedown/store/boltdb/store.go` | `New` | 配置解析链 + 建 bucket（只读模式跳过） |
| `index/upsidedown/store/boltdb/store.go` | `CompactWithBatchSize` | 分批清理值为 `{0}` 的词典垃圾行（issue #374） |
| `index/upsidedown/store/boltdb/store.go` | `Compact` | 用默认批量 100 调上者 |
| `index/upsidedown/store/boltdb/writer.go` | `Writer` | 无状态写入器，落在 `db.Batch` 上 |
| `index/upsidedown/store/boltdb/writer.go` | `NewBatchEx` | 预分配写入缓冲 + 返回批对象 |
| `index/upsidedown/store/boltdb/writer.go` | `ExecuteBatch` | 一次 bolt 合批事务提交 set/delete/merge |
| `index/upsidedown/store/moss/store.go` | `Store` | moss 后端：Collection + 可选下层 KVStore |
| `index/upsidedown/store/moss/store.go` | `New` | 三级配置覆盖 + 下层存储条件装配 |
| `index/upsidedown/store/moss/store.go` | `LowerLevelStore` | 暴露下层存储（可能为 nil） |
| `index/upsidedown/store/moss/store.go` | `Collection` | 暴露 moss 集合对象 |
| `index/upsidedown/store/gtreap/store.go` | `Store` | 纯内存写时复制 treap 后端 |
| `index/upsidedown/store/gtreap/store.go` | `New` | 强制 path 为空，否则 `os.ErrInvalid` |
| `index/upsidedown/store/gtreap/store.go` | `itemCompare` | 按字节序比较键，树的排序依据 |
| `index/upsidedown/store/gtreap/iterator.go` | `Iterator` | 异步遍历：goroutine + 单缓冲通道 + 取消通道 |
| `index/upsidedown/store/gtreap/iterator.go` | `Seek` | 前缀边界换算，跳到「下一个前缀」 |
| `index/upsidedown/store/gtreap/iterator.go` | `Next` | 从通道取下一个元素 |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)
- [upsidedown_store_api 接口](https://github.com/blevesearch/upsidedown_store_api)
- [bbolt 事务与 Batch](https://github.com/etcd-io/bbolt)
- [moss LSM 存储库](https://github.com/couchbase/moss)

## 与主核 / AI 的关系

主核 `engine/db/` 自己拥有存储层（pager + heap + WAL），Bleve 把存储层整个外置成可插拔后端。这条分界的代价在正确性、收益在灵活性，值得逐条对照。

**其一，接口下限决定系统下限。** 三个后端里最弱的那个（gtreap，无持久化无事务）定义了整套索引的语义下限。**给 agent 选存储时，先问「最弱的那个实现能保证什么」**，别只按最强的那个做设计。

**其二，原子批是硬需求，不是优化。** upsidedown 的「加新行 + 删旧行 + 词典增量」必须原子完成，否则词典计数永久偏斜、没有任何修复入口。**任何跨多条记录的写操作，都必须先确认存储提供原子批，否则要自己加补偿逻辑。**

**其三，预分配缓冲接口值得抄。** `NewBatchEx` 返回一块缓冲、调用方直接写进去，把「编码」与「分配」解耦。**agent 的批处理管道（批量嵌入、批量写向量库）都该采用这种「预算 → 申请 → 就地写」的模式。**

**其四，三级配置覆盖要写清楚优先级。** moss 的顺序是「库默认 → 注册表命名档 → 内联配置」，代码里注释明确标出。**配置来源一多就必须固定顺序并文档化**，否则同一份配置在不同部署下解析结果不同。

**其五，后台整理要有明确的触发条件与终止条件。** `CompactWithBatchSize` 用「某批删了 0 条」作为终止条件，而不是「删到空为止」——避免了空转。**清理类任务必须有可判定的收敛条件**，否则会变成永远跑不完的后台任务。
