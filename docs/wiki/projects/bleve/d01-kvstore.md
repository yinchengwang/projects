---
project: bleve
feature: kvstore
title: KV 后端与批写语义
page_type: feature
schema_version: 2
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

<figure class="wiki-viz" data-viz="bleve-d01-kvstore" data-kind="flow-chart" data-title="Bleve KV 后端与批写语义：一个小接口，三种落点"></figure>

## 一句话职责
给旧代索引提供「同一个小接口、三种落点」的键值后端：boltdb 落单文件 B+ 树、moss 走 LSM 式内存批 + 可选下层持久化、gtreap 是纯内存写时复制的平衡树，三者都必须兑现同一套批写与迭代语义。

场景一：定义一个索引用 boltdb —— KV 存在一个文件里。

场景二：用 gtreap —— 全部在内存，适合临时索引/测试。

场景三：moss —— 内存批写 + 可选下层（LowerLevelStore）。

这一页讲三件事：三个后端（机制）、批写与迭代语义（实现）、以及各后端的代价（取舍）。

## 先讲个场景
### 为什么要有多个 KV 后端

同一个倒排实现（upsidedown）可以落在三种不同的 KV 上：boltdb（单文件、事务、适合持久）、moss（LSM 内存批，可挂下层）、gtreap（纯内存、写时复制）。换后端不改索引逻辑 —— 这就是「接口与实现分离」。

### 接口的构成

一个 KV 后端要提供：Store（打开/关闭/迭代/批量写）、Writer（新建批、攒操作、执行）、Reader/Iterator（定位/推进/取值）、以及 Compact（压实）。

### 场景四：索引大小的增长

写入多了 boltdb 文件会变大 —— Compact 生成新文件回收删除页；或者 moss 的 flush 把内存批落到下层。

### 场景五：一次批量写入失败

boltdb 的批量在一个事务里，失败整批回滚；gtreap 没有事务 —— 要自己接受部分写入的可能。

### 场景六：断电后的恢复

boltdb 的 WAL（写时复制页）让断电后回到上一个已提交事务；gtreap 重启即丢；moss 看下层持久化。

### 场景七：读路径的前缀扫描

一个词项的命中就是一段连续 key：Iterator.Seek 到前缀起点，Next 逐项读出文档号。

## 数据结构长什么样
boltdb 后端：Store、New、Compact、CompactWithBatchSize；Writer 的 NewBatchEx、ExecuteBatch。

moss 后端：Store、New、LowerLevelStore、Collection —— LSM 式内存批写。

gtreap 后端：Store、New、itemCompare、Iterator（Seek、Next）—— 写时复制的平衡树（treap），完全在内存。

### boltdb Store 的字段

boltdb 的 Store 持有 *bolt.DB（单文件 B+ 树）与 path；New 打开或创建文件；Compact/CompactWithBatchSize 做压实。Writer 是一次 bolt.Update 事务。

### moss 的 Store 与 Collection

moss 的 Store 有 Collection（一组内存文档）、LowerLevelStore（可选的下层持久化）、WriteBatch；New 初始化。LowerLevelStore 是 interface —— 可接别的持久层。

### gtreap 的 Store 与 Iterator

gtreap 是一个 persistent treap（写时复制），Store 只持 root；itemCompare 定义键比较；Iterator 持当前节点栈，Seek 用二分定位，Next 沿树遍历。

### 迭代器的四个动作

Seek(key)：定位到大于等于 key 的第一项；Next()：推进到下一项；Key()/Value() 取当前项；Valid() 判断是否到头。upsidedown 的前缀扫描就用它。

### KV 包的接口定义

KV 包（bleve 的 kvstore 接口）定义：Store{Reader,Writer,Iterator,Close,Fullness,Compaction}；Writer{NewBatch, NewBatchEx, ExecuteBatch, Close}；Iterator{Seek, Next, Key, Value, Valid, Close}；Reader{Get}。

### boltdb 的 bucket 与 key

boltdb 的 Store 里 key 就是 upsidedown 行动键的字节 —— 没有额外分隔；一个 bucket 存全部行。

### moss 的内存段与写缓冲

moss 的写入先进入 write buffer（Collection 层），flush 时形成段文件（走下层）；读的时候把内存与下层合并。

### gtreap 的节点

gtreap 节点：key、val、priority（treap 的随机优先级）、left/right —— 写时复制（persistent）生成新树，旧树不变。

### Fullness 与 Compaction 接口

Fullness 报告空间占用（给上层决定要不要 compact）；Compaction 是压实入口。upsidedown 的 Store 可以通过这两个接口触发整理。

### boltdb 的 tx 与 writer

Writer 绑定一个 bolt.Tx（Update 事务），NewBatchEx 生成内部的 op 列表 —— 攒够后 ExecuteBatch 逐个执行然后 Commit。

### moss 的 WriteBatch 与分段

WriteBatch 累积写操作；moss 的段（segment）会合并（类似 LSM 的 compaction）。

### gtreap 的比较函数

itemCompare 比较两个 item 的 key（bytes.Compare）—— 树是 BST 按这个顺序。

### 三种后端的注册名

boltdb 注册名 boltdb；moss 注册名 mossStore 或 moss；gtreap 注册名 gtreap。新建索引时用 kvconfig 指定存储后端。

### Store 的路径

boltdb 需要文件路径；gtreap 没有路径（内存）；moss 可选路径（没有下层就纯内存）。

### 写时复制的共享

gtreap 的新树与旧树共享未改动的子树 —— 所以快照（旧 root）代价很低。

### moss 的下层接口

LowerLevelStore 是 moss 的「下层存储」抽象 —— 实现它就能把 moss 的内存批落到持久层；不实现就只在内存。

### boltdb 的 bolt.DB 结构

boltdb 的 DB 是整个文件的句柄 —— 里面是 bucket（B+ 树）的集合；一个 bucket 的 key 是 byte 串、value 也是 byte 串。

### 迭代器的 Valid

Valid() 为 false 表示迭代到头，Next 返回 false —— 调用方据此结束循环。

### 每个后端的 Iterator 返回

Iterator 的 Key/Value 是 []byte 切片 —— 归还底层缓冲区前调用方不要长期持有（可复制）。

### Iterator 的边界

Seek 到超出末尾的 key → Valid 直接 false。空 Store 的迭代器首次 Next 就 false。

### Value 的用途

对 upsidedown 的行来说，Value 是行体（词频、文档号等）的字节编码。

### Store 的 Close

Close 关掉 DB/释放内存树/刷缓冲 —— 关闭之后的所有操作报错。

## 一次操作里数据怎么变
写：Writer 创建批（NewBatchEx）、攒 Set/Delete 操作、ExecuteBatch 一次性提交。upsidedown 的一次文档更新就是一个批（删旧行 + 加新行）—— 批量的原子性就是文档更新的原子性。

读：Iterator 用 Seek 定位到前缀，Next 逐项推进，取 Key/Value —— 这就是倒排查询的基础（同一词项的行连续）。

后端的差异：boltdb 的批量是一个 bolt.Update 事务；gtreap 的批量只是内存树上的操作；moss 的批量先写内存。

### 一次 ExecuteBatch 的执行

upsidedown 构造一个 batch（要 Set 的行、要 Delete 的行）→ 交给 Writer.ExecuteBatch → boltdb 在一个 bolt.Update 事务里逐条执行。

### 一次前缀扫描

Iterator.Seek(prefix) → 循环 Valid 且 Key 前缀匹配 → 取 Value → 解析成行（ParseFromKeyValue）。

### 一次 gtreap 的写入

写时复制：每次插入生成新节点、路径上的节点都被复制（persistent tree）—— 旧版本仍可读。因此 gtreap 天然支持快照。

### 一次 moss 的 flush

moss 的写缓冲达到阈值时合并到下层（LowerLevelStore）—— 没挂下层则只留在内存。

### 一次 boltdb 事务的提交

bolt.Update 事务：写操作缓冲 → tx.Commit 时 fsync —— 原子提交。代价是：写多了会慢（fsync）。

### 一次迭代器遍历的内存占用

gtreap 的 Iterator 持栈（路径），内存 O(树高)；boltdb 的 Cursor 只是位置，内存 O(1)；moss 的迭代器合并多层。

### 一次 Compact 的效果

boltdb 的 Compact 把文件里的删除页与旧版本页清掉，生成一个新文件 —— 这个操作是离线的（要停写）。

### 一次读出整行的往返

Iterator 给 Key/Value 的字节 → ParseFromKeyValue 解出行的类型与字段 → 调用方拿到 TermFrequencyRow 等结构。

### 一次 batch 失败的回滚

boltdb 事务失败整批回滚（tx.Rollback）—— upsidedown 的文档更新因此是原子的。

### 一次 moss 的读合并

moss 迭代器同时读 write buffer 与下层段，按 key 归并 —— 保证迭代有序。

### 一次 gtreap 快照

取当前 root 即得到一份不可变视图 —— 写时不改旧树。所以它天然支持 MVCC 式的读。

### 一次 Compact 之后

boltdb 的 Compact 生成新文件，旧的用替换（或改名）—— 需要短时间停写。

### 一次 Delete 一行的往返

upsidedown 的 Batch.DeleteKey(key) → KV 的 Writer.Delete → 删掉该行（boltdb 里是 bucket.Delete）。

### 一次「新 batch」的初始化

NewBatch 给一个 Writer；upsidedown 用 NewBatchEx（带容量）。攒完调用 ExecuteBatch 交付。

### 一次 Get 的直查

Reader.Get(key) 直接取一个 key 的值 —— 不需要迭代（boltdb 用 bucket.Get）。

## 边界与常见误解
KV 层只管「键值存放」，不理解倒排语义 —— upsidedown 的行编码才是倒排语义的载体。

gtreap 完全在内存，重启即丢 —— 适合临时索引或测试。

boltdb 的 Compact / CompactWithBatchSize 定期压实以回收空间。

三个后端注册在同一张 kvstore 注册表里，按名字选 —— 换成哪个，索引行为不变。

- KV 不懂倒排

KV 后端只看 Key/Value 的字节 —— 它不知道「词项」「文档号」是什么。upsidedown 的行编码才是倒排语义的载体。

- gtreap 不持久

完全在内存，重启即丢 —— 适合临时索引。持久化要靠 boltdb 或挂下层的 moss。

- 注册表选择后端

三个后端都注册在 kvstore 注册表里，按名字选；名字来自索引元数据 index_meta.json 的 storage 字段。

- KV 后端可能不保证批量原子（gtreap 是内存树）—— 所以原子不是接口的承诺，而是后端的属性。
- boltdb 只有一个写者 —— 并发写会排队。

- gtreap 的批量没有回滚：失败时内存里可能留下部分新节点（但旧 root 仍可读）。

- 批量大小：NewBatchEx 允许预分配（容量提示），但不是必须的。

- Fullness 只是提示，不是精确统计 —— 上层据此决定是否 Compaction。

- 迭代器的顺序就是字节序 —— 与 key 的编码方式强相关，改编码就改顺序。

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
