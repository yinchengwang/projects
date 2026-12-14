---
project: bleve
feature: kvstore-pluggable-backends
title: KV Store 的可插拔后端：一份契约、四种存储语义与一次批量提交
page_type: feature
schema_version: 2
refs:
  - path: registry/store.go
    symbols: [RegisterKVStore, KVStoreConstructor, KVStoreConstructorByName, KVStoreTypesAndInstances]
  - path: index/upsidedown/upsidedown.go
    symbols: [UpsideDownCouch, Open, batchRows, mergeOperator]
  - path: index/upsidedown/store/boltdb/store.go
    symbols: [Name, Store, New, Reader, Writer, CompactWithBatchSize]
  - path: index/upsidedown/store/boltdb/writer.go
    symbols: [Writer, NewBatchEx, ExecuteBatch]
  - path: index/upsidedown/store/goleveldb/store.go
    symbols: [Name, Store, New]
  - path: index/upsidedown/store/goleveldb/writer.go
    symbols: [Writer, NewBatchEx, ExecuteBatch]
  - path: index/upsidedown/store/moss/store.go
    symbols: [Name, Store, New, Reader, LowerLevelStore]
  - path: index/upsidedown/store/moss/writer.go
    symbols: [Writer, NewBatchEx, ExecuteBatch]
  - path: index/upsidedown/store/gtreap/store.go
    symbols: [Name, Store, New, Reader, itemCompare]
---

# KV Store 的可插拔后端：一份契约、四种存储语义与一次批量提交

## 先讲个场景

同一个倒排索引，开发者想让它在测试里跑得飞快、不落盘，在生产里落到磁盘、重启后仍在，在另一台机器上又想用 LevelDB 而不是 BoltDB。如果倒排编码代码直接调用某个具体数据库的 API，这三类需求就要维护三套索引实现。UpsideDownCouch 的做法是把所有存储动作压到一个窄接口上：索引只用 `Get`/`Set`/`Delete`/`PrefixIterator`/`NewBatchEx`/`ExecuteBatch` 这几件事表达意图，具体是 BoltDB 的 B+tree、LevelDB 的 LSM、moss 的内存 treap 还是 gtreap 的纯内存结构，由建索引时传进来的一个字符串决定。

这个字符串叫 store name，经 `registry.KVStoreConstructorByName` 查表得到构造器，构造器接收 merge 算子与配置 map，返回一个 `KVStore`。四个后端在各自包的 `init()` 里用 `RegisterKVStore(Name, New)` 注册自己，所以「忘记 import 包」就会在运行时报 `ErrorUnknownStorageType`——编译器帮不上忙，这是注册表式插件的代价。

更重要的是，四个后端并不等价：BoltDB 与 goleveldb 持久化、用模拟 merge 做词典计数增量；moss 默认内存、可挂一个下层持久化存储、原生支持 merge；gtreap 纯内存，`path` 必须为空、`Close()` 是空实现。索引层不区分这些差异——它只表达「加一行」「删一行」「给词典计数加一」，后端各自决定怎么落实。理解这一点，才能明白为什么换后端不用动倒排代码，也才能明白为什么同一个索引在内存后端上重启就没了。

## 一句话职责

把索引对存储的全部需求收敛到 `upsidedown_store_api` 的 `KVStore` 窄接口，各后端在 `init()` 注册构造器，由 `KVStoreConstructorByName` 按名装配；索引只管发出 set/delete/merge 的批操作，后端决定事务、持久化与 merge 算子的语义。

## 机制是什么

### 一层接口、四个实现、一次注册表查找

`registry/store.go` 定义的 `KVStoreConstructor` 是 `func(mo store.MergeOperator, config map[string]interface{}) (store.KVStore, error)`。两个参数很有讲究：`mo` 是索引层提供的 merge 算子（就是 `row_merge.go` 里的 `upsideDownMerge`），`config` 来自索引元数据。也就是说，索引把自己的「怎么合并词典计数」注入给后端，而不是让后端知道倒排行格式——这是契约方向的关键：后端通用的 merge 能力 + 索引专属的合并规则，两者在构造期拼起来。

`UpsideDownCouch.Open()` 先 `KVStoreConstructorByName(udc.storeName)` 拿构造器，取不到返回 `ErrorUnknownStorageType`；拿到就用 `storeConstructor(&mergeOperator, udc.storeConfig)` 开存储；然后开 reader 读 `VersionKey`，判断是老索引还是新索引。整个装配过程中，索引层不知道自己脚下是 B+tree 还是 treap。

### 四种语义，一份契约

`boltdb` 用 `bolt.Open(path, 0600, bo)` 打开一个文件，默认 bucket 名 `bleve`，可配 `nosync`（牺牲崩溃一致性换建索引速度）、`fillPercent`、`initialMmapSize`、`read_only`。`Writer.ExecuteBatch` 开一个 `bolt.Tx(true)` 写事务，把所有 merge 先在事务内做 `Get`+`FullMerge`+`Put`，再执行普通 Put/Delete，`defer` 里按 err 决定 Commit 还是 Rollback——一批操作要么全落要么全不落。

`goleveldb` 用 `leveldb.OpenFile(path, opts)`，`defaultWriteOptions.Sync = true` 保证写落盘。它的 `Batch` 包一个 `leveldb.Batch`，Merge 走 `EmulatedMerge` 收集，`ExecuteBatch` 先把 merge 读旧值合并成 Put 塞进同一批，再 `db.Write(batch, opts)` 一次提交。

`moss` 用 `moss.NewCollection(options)` 建内存集合，`Reader()` 返回 `ms.Snapshot()`——读的是不可变快照，天然读写分离。它可通过 `mossLowerLevelStoreName` 配一个下层 `KVStore`，把内存数据持久化下去；`LowerLevelStore()` 暴露这个下层存储。它的 `NewBatchEx` 直接用 `ms.NewBatch(numOps, totalBytes)` 与 `Alloc` 预分配，Merge 走原生 `AllocMerge`——四个后端里唯一不需要模拟 merge 的。

`gtreap` 是最简实现：一个 `sync.Mutex` 保护 `*gtreap.Treap`，`itemCompare` 按 key 的字节序比较，`Reader()` 上锁取 treap 指针就解锁（靠写时复制保证快照安全）。`New()` 明确要求 `path` 为空，非空就返回 `os.ErrInvalid`；`Close()` 直接返回 nil。它是纯内存的，重启即空。

<figure class="wiki-viz" data-viz="bleve-kvstore-arch-layers" data-kind="arch-layers" data-title="Upsidedown 到 KVStore 接口再到四种后端的分层：倒排代码只依赖最窄的一层"></figure>

### 批量写为什么比逐条写快

`batchRows` 在提交前先做一次容量预扫描：统计 add/update/delete/merge 各多少条、键值总共多少字节，然后调 `NewBatchEx(KVBatchOptions{TotalBytes, NumSets, NumDeletes, NumMerges})`。这个调用返回一个共用字节缓冲 `buf` 与一个批对象：索引把每行的键值编码进同一个 buf，避免每行各自分配；后端拿到批后一次 `ExecuteBatch`。逐条写要有 N 次事务/日志/磁盘提交，批量写只有一次——这就是「批一次提交到后端事务」的含义。四个后端对 `NewBatchEx` 的实现各不相同：`boltdb`/`goleveldb` 只是 `make([]byte, TotalBytes)` 加一个普通批，`moss` 真正用 numOps 与 totalBytes 预分配原生批，`gtreap` 用模拟批。索引层看到的是同一个方法。

### merge 算子：索引规则注入后端

词典计数不能直接 Set 绝对值，否则并发写会互相覆盖。`dictionaryDeltas` 把一批写压成每个词一个 ±N，交给 `wb.Merge`。boltdb/goleveldb/gtreap 没有原生 merge，靠 `store.EmulatedMerge` 先把同键的所有 operand 收集起来，`ExecuteBatch` 时 `Get` 旧值、`FullMerge` 算出新值、转成一次 Put。moss 有原生 merge，直接把每个 operand 交给 `AllocMerge`。两条路径的最终语义一致：同一批里的多个 +1 可以合并，不会丢更新。

<figure class="wiki-viz" data-viz="bleve-kvstore-batch-seq" data-kind="sequence-diagram" data-title="一次批量写穿过 KVStore 的调用链：预扫描缓冲、Set/Delete/Merge、一次 ExecuteBatch 提交"></figure>

## 数据结构长什么样

### 后端能力矩阵

| 后端 | 注册名 | 持久化 | 事务/原子性 | merge 实现 | Reader 语义 |
|---|---|---|---|---|---|
| boltdb | `boltdb` | 文件（B+tree） | `bolt.Tx` 写事务 | 模拟：批内 Get+FullMerge+Put | bolt 读事务 |
| goleveldb | `goleveldb` | 文件（LSM） | `leveldb.Batch` 原子写 | 模拟：读旧值合并成 Put | leveldb snapshot |
| moss | `moss` | 默认内存，可挂下层 | `moss.ExecuteBatch` | 原生 Merge | `Snapshot()` 不可变快照 |
| gtreap | `gtreap` | 纯内存 | 单写锁 + COW | 模拟 | 上锁取 treap 指针 |

`metrics` 包是一个装饰器：它用 `KVStoreConstructorByName(name)` 包住真实后端，加上计数统计，本身不存数据。`null` 后端只用于基准测试。这两个不算「第四种存储语义」，但是同一接口下的组合方式——接口窄到可以被包装，这是可插拔设计的副产品。

### 配置即元数据

后端配置存在 `index_meta.json` 里，随索引持久化。重建索引时用同一份配置打开同一个后端。`boltdb.New` 从 config 读 `path`、`bucket`、`nosync`、`fillPercent`、`read_only`、`initialMmapSize`；`moss.New` 读 `mossCollectionOptions`（一个 JSON 对象）、`mossCollectionOptionsName`（指向 `RegistryCollectionOptions` 里的预设）、`mossLowerLevelStoreName` 与 `mossLowerLevelMaxBatchSize`。配置可以嵌套——moss 的下层存储本身也是按名注册的 `KVStore`，`lower.go` 再查一次注册表。这种「后端套后端」组合让内存缓存 + 持久化落盘的混合形态不用写新代码。

### 写路径与读路径各自只用一个对象

倒排代码里没有一个变量叫「boltdb」或「leveldb」。写侧只有一个 `store.KVWriter`，由 `udc.store.Writer()` 返回；读侧只有一个 `store.KVReader`，由 `udc.store.Reader()` 返回。前者负责开批、填操作、提交；后者负责 `Get`、`PrefixIterator`、`Close`。`batchRows` 接收的 writer 参数是从 `UpsideDownCouch.Batch` 一路传下来的，中间没有任何类型断言——直到 `ExecuteBatch` 内部，后端才把 `KVBatch` 断言回自己的具体类型（boltdb 断言成 `*store.EmulatedBatch`，goleveldb 断言成 `*Batch`，moss 断言成 `*Batch`）。断言失败返回 `wrong type of batch`，这是接口边界上唯一一处运行时类型 Checks——它保证传进来的批确实是同一后端造出来的。

### EmulatedBatch 与 EmulatedMerge 的分工

`upsidedown_store_api` 提供两个通用辅助：`NewEmulatedBatch(mo)` 把 Set/Delete 收进 `Ops` 切片、把 Merge 收进一个 `EmulatedMerge`；后者按 key 把多个 operand 聚成 `map[string][][]byte`。boltdb 与 gtreap 的 Writer 直接用 `NewEmulatedBatch`，goleveldb 与 moss 的 Batch 里则嵌一个 `EmulatedMerge`，但 Set/Delete 走后端原生批。分工规则很清楚：**后端有原生批就用原生批存 Set/Delete，没有就用通用 Ops 切片；merge 几乎都先模拟收集，除非后端自己有 merge 通道**。moss 的 `AllocMerge` 是唯一的例外——它把模拟收集到的 operand 逐个转成原生 merge 调用，但收集这一步仍复用 `EmulatedMerge`。

### 两个默认值

`Config` 提供 `DefaultKVStore` 与 `DefaultMemKVStore` 两个默认名，测试里分别对应 file 与 mem 两条路径。用户用 `NewUsing(path, mapping, indexType, kvstore, kvconfig)` 显式指定后端名；`New(path, mapping)` 走默认。后端名一旦写进元数据，打开索引时就从元数据读回，不是每次都让用户传——这保证了「建索引时选的存储， reopen 时还是同一个」。

### 接口为什么这么窄

`KVStore` 只暴露 `Get`/`Set`/`Delete`/`Merge`/`NewBatchEx`/`ExecuteBatch`/`Reader`/`Writer` 这些动词，没有事务嵌套、没有范围扫描、没有二级索引。倒排索引真正需要的就是「按键写字节、按键读字节、批量提交、词典计数做加法」——接口窄到刚好覆盖这些需求，不多一分。好处是四个后端都用极少代码就能接入：gtreap 只要一把锁加一棵 treap，moss 直接把原生集合包一层。代价是任何需要新能力的场景（比如按前缀批量删除）都得绕道：索引层要么把它表达成多次单键 Delete，要么给接口加方法——而加方法意味着四个后端都要补实现。这个取舍把复杂度压在「接口稳定」上，宁可让个别操作笨一点，也不让后端实现膨胀。

### 一个批次的结构

`KVBatch` 里的操作不是对象数组，而是编进共用字节缓冲的键值对序列：每个 Set 是一条 `key bytes → value bytes`，每条 Merge 是一个 `key → operand`，Delete 只需 key。`NewBatchEx` 拿到的 `KVBatchOptions` 提前告知总字节数与各类操作数量，让后端能在真正写入前一次性分配好缓冲与原生批。这个设计意味着索引层与后端之间传递的是「已经序列化好的字节」，而不是待序列化的对象——键值编码只做一次，四个后端拿到的是同一份字节流。代价是后端无法理解值的语义（它看到的是不透明的 `[]byte`），这也正是 merge 算子必须由索引注入的原因：只有索引知道某个键的值该怎么加。

## 怎么实现的

### 第一步：init 注册

每个后端文件末尾都有 `func init() { registry.RegisterKVStore(Name, New) }`。`RegisterKVStore` 检查重名，重名返回 `attempted to register duplicate store named '...'` 并 panic。名字来自各包的 `Name` 常量：`boltdb`、`goleveldb`、`moss`、`gtreap`。调用方必须 `import _ "github.com/blevesearch/bleve/v2/index/upsidedown/store/boltdb"` 才有这个副作用，编译器不会提醒漏 import。

### 第二步：构造期注入 merge 算子

`UpsideDownCouch.Open()` 拿到构造器后传 `&mergeOperator` 与 `udc.storeConfig`。`mergeOperator` 是 `row_merge.go` 里的包级变量，实现了 `FullMerge`/`PartialMerge`/`Name`。构造器把它存进 `Store.mo`：boltdb 的 `Store.mo`、goleveldb 的 `Store.mo`、moss 直接赋给 `options.MergeOperator`、gtreap 存进 `Store.mo`。后端因此知道「遇到 merge 操作数时怎么算出新值」，却不需要知道键是词典行。

### 第三步：boltdb 的批执行

`boltdb.Writer.NewBatchEx` 返回 `make([]byte, options.TotalBytes)` 与 `NewEmulatedBatch(mo)`。`ExecuteBatch` 断言批类型是 `*store.EmulatedBatch`，开写事务，先遍历 `Merger.Merges`：对每个键 `bucket.Get` 旧值，`mo.FullMerge` 合并，再 `bucket.Put`；再遍历 `Ops`：值非 nil 走 Put，nil 走 Delete。任一错误通过 `defer` 触发 Rollback，成功则 Commit。`bucket.FillPercent` 用配置值，影响页分裂阈值。

### 第四步：goleveldb 的批执行

`goleveldb.Batch` 同时持有 `merge *EmulatedMerge` 与 `batch *leveldb.Batch`。`Set` 走 `batch.Put`、`Delete` 走 `batch.Delete`、`Merge` 只收集到 `merge`。`ExecuteBatch` 先处理 merge：逐个 `db.Get` 旧值（忽略 `ErrNotFound`）、`FullMerge` 算新值、`batch.Put` 塞回同一批；最后 `db.Write(batch, defaultWriteOptions)` 一次提交。这里 merge 的读在批外、写在批内——若同一键既有普通 Set 又有 Merge，顺序由遍历顺序决定，索引层的 `batchRows` 保证同一个词典键只以 Merge 形式出现，不会混 Set。

### 第五步：moss 的原生 merge 与快照读

`moss.New` 把 `options.MergeOperator` 设为注入的算子、`DeferredSort` 设为 true，再 `moss.NewCollection(options)` 并 `Start()`。`Reader()` 直接返回 `ms.Snapshot()` 包装，读操作不阻塞写。`Writer.NewBatchEx` 用 `ms.NewBatch(numOps, totalBytes)` 分配原生批，`Alloc(totalBytes)` 取得共用缓冲；`Set`/`Delete` 在缓冲非空时走 `AllocSet`/`AllocDel`，`Merge` 把 operand 拷进缓冲后走 `AllocMerge`。`ExecuteBatch` 遍历 Merges 逐个 `AllocMerge`，最后 `ms.ExecuteBatch(batch, WriteOptions{})`。这是唯一不需要 `FullMerge` 读旧值的路径——moss 集合内部自己合并。

### 第六步：gtreap 的纯内存路径

`gtreap.New` 要求 `config["path"]` 是空串，否则返回 `os.ErrInvalid`——用配置强行声明「这个后端不落盘」。`Store` 只有一个 mutex、一个 `*gtreap.Treap` 与 merge 算子。`Reader()` 上锁读 treap 指针、立刻解锁，返回的 reader 持有这个不可变根；写侧通过 copy-on-write 生成新根，老 reader 看到的快照不被改写。`Writer.NewBatch` 用 `NewEmulatedBatch(mo)`，`ExecuteBatch` 在锁内逐条应用 Set/Delete/Merge。`Close()` 空实现——没有文件要关。

### 第七步：索引层完全不变

对比 f09 的 `batchRows`：它只调 `writer.NewBatchEx(...)`、`wb.Set`、`wb.Delete`、`wb.Merge`、`writer.ExecuteBatch(wb)`。这五个动作对所有后端一样。索引层唯一因后端不同而变化的，是「merge 会不会被模拟」这个性能特征，以及「重启后数据还在不在」这个语义特征——两者都不影响正确性代码。

### 第八步：Compact 是后端专属能力

`boltdb.Store` 额外提供 `Compact()`/`CompactWithBatchSize(batchSize)`：循环扫 `'d'` 前缀的词典行，把值为 `{0}` 的项删掉，每批最多 batchSize 个，直到某一批一个都没删。这是 issue #374 的 workaround——词典计数减到 0 后行留着会积累垃圾。这个能力不在 KVStore 通用契约里，是 boltdb 实现额外暴露的；索引层不依赖它，运维可以单独调。goleveldb 也有自己的 `Compact`，语义类似但批次不同——「通用接口 + 后端专属逃生舱」在这里体现得很清楚。

### 组合：moss 套一个下层后端

`moss.New` 里有一段「后端套后端」的组合逻辑：若配置给了 `mossLowerLevelStoreName`，且 `options.LowerLevelInit`/`LowerLevelUpdate` 都为空，就调 `lower.go` 的 `initLowerLevelStore`——它再次用 `registry.KVStoreConstructorByName(name)` 查注册表，构造一个真实的 KVStore 作为 moss 的下层，再把它的 Init/Update 回调填进 moss options，`maxBatchSize` 控制往下刷的批大小。`LowerLevelStore()` 把这个下层存储暴露出来供统计与诊断。结果是「内存集合 + 持久化落盘」的混合形态不用写新后端代码——只要注册表里已有可用的持久化实现。moss 的 `mossAbortCloseEnabled` 还允许 Close 时以 Abort 模式关掉下层，用于异常退出测试。

### 一次装配的完整调用链

从用户调用看：用户传 store name 给 `NewUsing` → `newIndexUsing` 把名字写进 `indexMeta` → `indexTypeConstructor` 造出 `UpsideDownCouch` → `Open()` 用 `KVStoreConstructorByName` 查构造器 → 构造器用 `mo` 与 config 造出具体 Store → `Reader()` 读 VersionKey 判断新老索引 → 老索引 `loadSchema`，新索引写初始行。整个链条里，store name 只出现在用户入参与元数据里，倒排代码从不接触它。这正是「换存储不改业务代码」在调用链上的落点。

<figure class="wiki-viz" data-viz="bleve-kvstore-restart-diff" data-kind="state-diff" data-title="持久化后端与内存后端在重启后的索引可见性：gtreap 重启即空"></figure>

## 一次操作里数据怎么变

以一次写入两篇文档、各自含词 `beer` 为例，索引层产出这批操作：两条 `t` 行 Set、一条 `d` 行的两个 +1 operand Merge、两条 `b` 行 Set。`NewBatchEx` 申请 `TotalBytes` 长度的共用缓冲，把六条操作的键值编码进去。

| 后端 | Merge 怎么处理 | 提交动作 | 重启后 |
|---|---|---|---|
| boltdb | `Get(d|beer)` → `FullMerge` → `Put` | 一个 `bolt.Tx` 写事务 | 数据仍在 |
| goleveldb | `Get(d|beer)` → `FullMerge` → `batch.Put` | 一次 `db.Write` | 数据仍在 |
| moss | `AllocMerge` 交给集合 | 一次 `ms.ExecuteBatch` | 默认内存即空；配下层存储则在 |
| gtreap | `EmulatedMerge` 在锁内算 | 锁内逐条应用 | 必然为空 |

两条 +1 operand 在 boltdb/goleveldb/gtreap 由 `EmulatedMerge` 先收集到同一键下，`FullMerge` 一次算出 count=2；在 moss 由原生 merge 累加。结果相同：词典行值是 2，与两条 posting 一致。差别只在执行路径与持久化。

### 预搜索数据也一样穿过接口

同义词定义（`IndexSynonym`）与普通文档写在同一份 KV 里，只是行的编码类型字节不同。因此换后端对查询侧完全透明——`ExtractSynonyms` 用的 `ThesaurusReader` 来自同一个 `IndexReader`，背后还是那个 KVStore。后端的选择影响的是所有数据的驻留位置，不是某一类数据的读写方式。

### 内存后端的适用场景

gtreap 与默认 moss 适合单元测试、临时索引、一次性建完就丢的中转场景：启动快、无文件 IO、无需清理磁盘。`NewMemOnly` 走的就是内存后端。生产场景若要求重启可见，就必须选 boltdb/goleveldb 或给 moss 配下层存储——`New` 时写进元数据的后端名决定了 `Open` 时重新构造哪一个。

### 批量写与逐条写的量化差别

假设一批写要落 1,000 行：逐条路径是 1,000 次 `Writer()` 调用、1,000 次 `wb.Set`、1,000 次 `ExecuteBatch`，每次都开事务、写日志、等提交；批量路径只有 1 次 `NewBatchEx`、1,000 次 `Set` 到共用缓冲、1 次 `ExecuteBatch`。对 boltdb 来说，后者意味着一个写事务里连续 Put 1,000 次，页分裂与 freelist 更新在同一事务内完成；对 goleveldb 来说，1,000 条操作进一个 `leveldb.Batch`，一次 `db.Write`；对 moss 来说，一个 `moss.Batch` 原子执行。IO 次数从 O(N) 降到 O(1)，这是 `batchRows` 宁可先做一遍容量预扫描也要用批的根本原因。

### 多索引共享进程时的语义隔离

同一进程可以打开多个索引，各自选不同后端——`registry` 是进程级的构造器表，但 `Store` 实例是每索引一份。boltdb 用一个文件路径锁定一个后端实例，goleveldb 同理；gtreap/moss 是纯内存实例，互不共享。索引层通过 `udc.store` 持有自己的实例，不依赖任何全局变量（除了注册表本身）。这让「一个进程里，索引 A 落盘、索引 B 只存内存」成为可行配置——对 agent 这类同时需要长期记忆与临时会话索引的场景很实用。

### 从选后端到重启恢复的完整链路

把六步连起来看：建索引时 `NewUsing` 把后端名与配置写进 `index_meta.json`；`UpsideDownCouch.Open` 读元数据、查注册表拿构造器、把 `upsideDownMerge` 作为 merge 算子传进去，后端实例就此定型；写入时每批文档先 `NewBatchEx` 申请共用缓冲、编码六条操作、调一次 `ExecuteBatch`；读取时 `Reader()` 拿到的快照屏蔽了并发写；关闭时 `Close()` 由后端决定要不要 fsync；重启后重复第二部，从同一份元数据构造出同一后端，再读 `VersionKey` 判断索引版本。这条链里「后端名」是唯一的持久化工——它一旦写进元数据，后续每次 reopen 都自动复现同一个存储选择，用户不必再传。

### 同一接口下的失败语义差异

四个后端对「批中途失败」的处理并不相同。boltdb 用 `bolt.Tx` 把整批包在一个写事务里，失败 `Rollback`，一批要么全落要么全不落。goleveldb 的 `leveldb.Batch` 是原子写，`db.Write` 失败则整批不生效。moss 的 `ExecuteBatch` 对集合的更新是一次性的，但它默认内存、失败后重启即丢。gtreap 在锁内逐条应用，没有事务概念——若中途 panic，前几条已经改了 treap，不存在回滚。索引层不感知这些差异：它只看到 `ExecuteBatch` 返回 error 与否。对需要严格原子性的调用方，这意味着「换后端」不只是换性能，也换失败语义——这是窄接口刻意隐藏的细节，选后端时得自己清楚。

## 关键取舍

### 取舍一：窄接口换可替换性

只暴露读写与批操作，不暴露后端特有的范围锁、压缩、统计能力。好处是倒排代码完全不依赖具体数据库；代价是后端的高级能力（boltdb 的 Compact、moss 的快照细节）只能通过类型断言或额外方法使用，无法统一表达。

### 取舍二：注册表 + init 副作用

加一个新后端只需实现接口并在 `init()` 里注册，不用改索引代码。代价是依赖编译器看不见——漏 import 包就运行时报 `ErrorUnknownStorageType`。这与 Bleve 的分析器、段插件是同一种取舍：用运行时灵活性换编译期检查。

### 取舍三：merge 算子注入而非后端内置

词典计数规则留在索引层，后端只提供通用 merge 通道。好处是后端不认识倒排行格式、可独立复用；代价是没有原生 merge 的后端要模拟——多一次读旧值，且并发正确性依赖事务或锁。

### 取舍四：内存后端不伪装持久化

gtreap 直接拒绝非空 path，`Close()` 是空实现，不假装自己能落盘。这种「诚实的能力声明」让配置层的错误在构造期就暴露，而不是等重启后数据丢失才发现。

## 边界与常见误解

**误解一：以为 gtreap 能落盘。** 不能；`New` 要求 path 为空，非空直接 `os.ErrInvalid`，`Close()` 什么都不做。

**误解二：以为 moss 一定是纯内存。** 默认内存，但可通过 `mossLowerLevelStoreName` 挂一个下层 KVStore 做持久化。

**误解三：以为所有后端都原生支持 merge。** 只有 moss 用原生 `AllocMerge`；boltdb/goleveldb/gtreap 都用 `EmulatedMerge` 模拟，批执行时读旧值再 `FullMerge`。

**误解四：以为 boltdb 的批靠 bolt 原生 merge。** bolt 没有 merge 算子；`ExecuteBatch` 在写事务里把 merge 展开成 Get+FullMerge+Put。

**误解五：以为 `NewBatchEx` 在所有后端都预分配原生批。** 只有 moss 用 numOps/totalBytes 真正分配；另两个只 `make([]byte, TotalBytes)` 作编码缓冲。

**误解六：以为换后端要改倒排代码。** 不用；索引只调 `NewBatchEx`/`Set`/`Delete`/`Merge`/`ExecuteBatch` 五个动作。

**误解七：以为注册后端要先显式调用某个注册函数。** 只在包 `init()` 里自动注册；忘记 import 包就查不到构造器。

**误解八：以为后端名每次打开索引都要重新传。** 不用；名字写进索引元数据，`Open()` 从元数据读回。

**误解九：以为 `Compact` 是通用接口方法。** 不是；它是 boltdb/goleveldb 实现额外暴露的后端专属清理能力。

**误解十：以为内存后端与持久化后端的写入结果不同。** 逻辑结果一致（同样的行、同样的词典计数），差别只在重启后是否可见与执行路径的性能。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `registry/store.go` | `RegisterKVStore` | 后端构造器注册表 |
| `index/upsidedown/upsidedown.go` | `Open` | 按元数据里的后端名装配 KVStore |
| `index/upsidedown/row_merge.go` | `mergeOperator` | 注入后端的词典计数合并规则 |
| `index/upsidedown/store/boltdb/writer.go` | `ExecuteBatch` | bolt 写事务内展开 merge 并提交 |
| `index/upsidedown/store/goleveldb/writer.go` | `ExecuteBatch` | 模拟 merge 后一次 `db.Write` |
| `index/upsidedown/store/moss/writer.go` | `ExecuteBatch` | 原生 `AllocMerge` + `ms.ExecuteBatch` |
| `index/upsidedown/store/moss/store.go` | `Reader` | `Snapshot()` 不可变读视图 |
| `index/upsidedown/store/gtreap/store.go` | `New` | 内存后端拒绝非空 path |

## 参考

- [Bleve 源码仓库](https://github.com/blevesearch/bleve)：四个 store 包与注册表、装配点的全部符号出处。
- [upsidedown_store_api 契约](https://github.com/blevesearch/upsidedown_store_api)：`KVStore`/`KVReader`/`KVWriter`/`KVBatch` 的接口定义。
- [bbolt 文档](https://pkg.go.dev/go.etcd.io/bbolt)：`bolt.Tx` 的读事务与写事务语义。
- [LevelDB Batch 与 WriteOptions](https://github.com/google/leveldb/blob/main/doc/index.md)：原子批写与 Sync 选项的说明。
- [moss 存储库](https://github.com/couchbase/moss)：内存集合、快照读与原生 merge 算子的实现背景。

## 与主核 / AI 的关系

主核（`engine/db/`）自持 pager/heap/WAL，存储与索引同层绑定；UpsideDownCouch 把存储外置成按名装配的插件。五条工程启示：

1. **窄接口是可替换性的前提。** 五个动作就能表达全部存储需求，换实现才不动业务代码。给 agent 设计记忆后端时，先把接口压到「读写批事务」这种最小集合，再谈实现。
2. **注册表把依赖变运行时。** init 注册的灵活性要配「列出已注册项」的诊断入口（`KVStoreTypesAndInstances`），否则拼错名字只能等到运行时报错。
3. **规则注入优于后端内置。** merge 算子由索引提供、后端只给通道，让通用存储不必认识业务格式。这类「能力通道 + 策略注入」的分层在多后端系统里反复出现。
4. **能力差异要诚实暴露。** gtreap 拒绝非空 path、moss 声明下层存储，把「能不能持久化」写进构造期检查；不要用一个假装统一的接口掩盖语义差别。
5. **批量提交是可插入点与性能杠杆的同一处。** `NewBatchEx` 一次预分配 + `ExecuteBatch` 一次提交，既让四种后端有统一插入点，又把 N 次事务压成一次。给 agent 设计工具调用链时，批边界同样应放在接口层而不是每个实现里。
