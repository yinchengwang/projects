---
project: weaviate
feature: object-delete-tombstone
title: 对象删除与墓碑标记的可见性：即时不可见与延迟回收
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/shard_write_delete.go
    symbols: [DeleteObject, deleteObject, cleanupInvertedIndexOnDelete, AppendChangeLogDelete]
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [Get, GetErrDeleted, getWithConsistentView, Delete, DeleteWith, keepTombstones]
  - path: adapters/repos/db/lsmkv/memtable.go
    symbols: [get, setTombstone, errorFromTombstonedValue]
  - path: adapters/repos/db/lsmkv/binary_search_tree.go
    symbols: [setTombstone, tombstone, get]
  - path: adapters/repos/db/lsmkv/segment_group.go
    symbols: [getWithSegmentList, existsWithSegmentList]
  - path: adapters/repos/db/lsmkv/compactor_replace.go
    symbols: [compactorReplace, cleanupTombstones, writeKeys]
  - path: adapters/repos/db/lsmkv/segment_group_compaction.go
    symbols: [cleanupTombstones]
  - path: entities/lsmkv/errors.go
    symbols: [NotFound, Deleted, ErrDeleted, IsDeleted, IsDeletedOrNotFound]
  - path: adapters/repos/db/shard_read.go
    symbols: [ObjectByID]
---

# 对象删除与墓碑标记的可见性：即时不可见与延迟回收

## 先讲个场景

你在做一个用户档案库，某个用户点了「注销」，客户端发来一次 `DeleteObject`。你期望两件事同时成立：一是删除**立刻**生效——紧接着按 UUID 查这个对象必须查不到，不能因为后台还在刷盘就返回一段旧档案；二是删除**不能太贵**——不能为了抹掉一条记录就去重写几个吉字节的段文件，否则一次注销会卡住整条写入链。

Weaviate 给出的答案不是「把字节从磁盘上抠掉」，而是「盖一个墓碑标记」。删除请求返回时，对象的主桶里多了一条 `tombstone` 为真、值为空的记录，它盖在旧值上面；后续读路径一碰到这个标记就把它当成「已删除」，直接返回不存在。真正的字节回收被推迟到段合并窗口：等旧段和新段被归并成一段时，合并器才有机会把墓碑和它遮蔽的旧版本一起丢弃。

这里有三个容易被低估的卡点。第一，「不可见」不是靠一个布尔开关实现的，而是靠**读路径上的短路**：`Bucket.Get` 把 `Deleted` 和 `NotFound` 一起折叠成 `nil`，而 `GetErrDeleted` 保留错误语义给需要区分二者的调用方。第二，一个对象的删除远不止主桶一条记录——它带着 docID 的二级键，还要清理倒排索引、变更日志、哈希树与向量索引队列，任何一处漏掉都会留下「对象查不到但过滤还能命中」的幽灵。第三，墓碑什么时候能真正清掉，取决于段组合并时 `cleanupTombstones` 这个派生布尔，它不是桶的固定属性，而是「桶关了 `keepTombstones` 且参与合并的左段是最老段」这一组合条件。这一页就把这条链路从 `Shard.deleteObject` 一路拆到 `compactorReplace.writeKeys`，把每一步的判定与数据结构讲清楚。

## 一句话职责

`Shard.deleteObject` 先在主桶按 UUID 找到对象并取出其 docID，再用 `Bucket.Delete` 或 `Bucket.DeleteWith` 往 memtable 追加一条带二级键的墓碑，随后清理倒排、写变更日志与哈希树、刷 WAL、投递向量索引删除；`Bucket.getWithConsistentView` 在读路径上遇到墓碑立即返回 `Deleted`，让对象即时不可见；`compactorReplace` 只在合并最老段且桶未开启 `keepTombstones` 时才把墓碑与旧版本一起丢弃，从而把空间回收推迟到合并窗口。

## 机制是什么

### 删除是追加，不是原地擦除

`lsmkv` 的 memtable 是一棵红黑树，删除在这里不删节点，而是调用 `binarySearchTree.setTombstone`。源码注释写得很直白：即使这个键在 memtable 里根本不存在，也要**主动插入一个带墓碑的节点**，因为这条删除需要传播到磁盘段——磁盘段里可能躺着一个更早创建的同名实体。于是删除操作的物理形态是「新增一条墓碑记录」，而非「抹掉一条旧记录」。

`Memtable.setTombstone` 先构造一个 `segmentReplaceNode`，其中 `tombstone` 为 `true`、`value` 为 `nil`，然后把这个节点写进 commitlog，再在内存树上调用 `setTombstone`。这个顺序关键：日志先落盘，内存树后更新，所以进程在两步之间崩溃时，重放 WAL 仍能把墓碑恢复出来，不会出现「内存里删了、日志里没删」的丢删。

### 「不可见」由读路径上的三道短路实现

`Bucket.Get` 表面只有几行：调 `b.get`，若错误满足 `lsmkv.IsDeletedOrNotFound` 就返回 `nil, nil`。真正判定发生在 `getWithConsistentView`，它按一致性视图里的 memtable 顺序逐个查：

- 查到值且无错，直接返回（replace 策略下最新值优先）。
- 查到 `lsmkv.IsDeleted`，**立即返回**，不再看磁盘段。注释点明原因：memtable 总是最新的，既然最新层说删了，旧段里再有什么都无意义。
- 查到 `NotFound` 才继续往下一层 memtable、再往段组走。

段组层面 `SegmentGroup.getWithSegmentList` 用同样的逻辑，只是遍历方向相反：从最新段往最老段扫（`i` 从 `len(segments)-1` 递减），命中 `IsDeleted` 立刻返回错误，只有 `NotFound` 才继续往前找。这两个方向相反的循环合起来，构成了「内存新→磁盘旧、新段优先→老段兜底」的完整裁决链。

<figure class="wiki-viz" data-viz="weaviate-tombstone-read-flow" data-kind="flow-chart" data-title="删除后读路径跳过墓碑的分叉：memtable 与段组两层短路分别在哪一步返回"></figure>

### 墓碑是带时间戳的错误值，不是空字节

`entities/lsmkv/errors.go` 定义了两个哨兵错误 `NotFound` 与 `Deleted`，以及一个带时间的 `ErrDeleted`。`ErrDeleted` 的 `Unwrap` 返回 `Deleted`，于是 `errors.Is(err, Deleted)` 与 `IsDeleted(err)` 都能识别它。`IsDeletedOrNotFound` 把 bare 哨兵、包装错误和 `ErrDeleted` 一并收拢。

墓碑值里塞的是什么？`errorFromTombstonedValue` 把存下来的字节解成 `ErrDeleted`——段内节点在 9 字节头之后的值区若被标记为删除，那段字节就是删除时间。段内节点的解析函数 `replaceStratParseData` 在读到这条错误时调用它，把磁盘上的墓碑还原成一个可判定的错误，而不是一段空值。这就是为什么 `DeleteWith` 能接受 `deletionTime`：时间戳随墓碑一起持久化，供副本间的最后写入获胜（LWW）仲裁使用。

### 空间回收要等合并窗口

墓碑留在桶里是安全的，但不会自动消失。`Bucket` 有个 `keepTombstones` 字段，注释说明：墓碑默认会被复制到合并后的段，只有与最老（第一）段合并时才能完全移除，因为再往前没有更早的段需要它去遮蔽。`segment_group_compaction.go` 把这个规则写成一行派生布尔：

```go
cleanupTombstones := !sg.keepTombstones && pair[0] == 0
```

也就是说，只有「桶不要求保留墓碑」且「参与合并的左段下标是 0」两个条件同时成立，`cleanupTombstones` 才为真。它随后被传给 `compactorReplace`、`compactorSetCollection`、`compactorMapCollection`、`roaringset.NewCompactor` 等各策略合并器。那些合并器在归并两路段流时，凡是遇到 `cleanupTombstones && IsDeleted(err)` 的条目就直接跳过、不写进新段——旧版本与墓碑在这一刻一起消失，空间才真正回收。

<figure class="wiki-viz" data-viz="weaviate-tombstone-state-diff" data-kind="state-diff" data-title="墓碑写入前后同一键的差异：新版本盖住旧值，旧值等合并才消失"></figure>

### 对象的删除是一次跨组件广播

主桶墓碑只是第一步。`Shard.deleteObject` 在拿到 docID 之后还要完成四件事：`cleanupInvertedIndexOnDelete` 清掉倒排索引里指向这个 docID 的帖子；`AppendChangeLogDelete` 把删除事件写进变更日志供异步复制重放；`mayDeleteObjectHashTree` 更新哈希树以便副本校验；`store.WriteWALs` 刷所有缓冲 WAL；最后遍历每个向量队列和 geo 队列调 `queue.Delete(docID)`。任何一步失败都会让函数返回错误，但前面的墓碑已经写入——这是个重要的语义：**删除在存储层是幂等且不可逆的，重试一次只会再盖一层墓碑，不会「删两次」。**

### 边界：逻辑删与物理删的分工

这套设计把「可见性」与「空间回收」彻底解耦。可见性由墓碑在读路径上的短路保证，是同步的、即时的；空间回收由段合并保证，是异步的、延迟的。两者互不阻塞：即使合并因为段还在被读而一直推迟，删除依然即时生效；即使删除瞬间涌入上万条墓碑，读性能只受「多跳过几个节点」影响，不会触发写放大。代价是墓碑在合并前持续占用空间，且读路径要多做一次错误判定与分支跳转。

<figure class="wiki-viz" data-viz="weaviate-tombstone-compaction-machine" data-kind="step-machine" data-title="删除标记随段合并被清理的推进过程：从墓碑写入到最老段合并回收"></figure>

## 数据结构长什么样

### 墓碑节点的字段布局

`Memtable.setTombstone` 构造的 `segmentReplaceNode` 是理解墓碑形态的核心。它复用与正常写入完全相同的节点结构，只是把两个字段拨到特殊值：

| 字段 | 正常写入 | 墓碑写入 | 语义 |
|---|---|---|---|
| `primaryKey` | 对象 UUID 的 16 字节 | 同一个 UUID | 定位键，与旧版本相同 |
| `value` | 对象二进制载荷 | `nil` | 无有效载荷 |
| `tombstone` | `false` | `true` | 判定此节点是删除标记 |
| `secondaryKeys` | docID 的二级键 | 同一个 docID 二级键 | 供按 docID 反查与倒排清理 |
| `secondaryIndexCount` | 桶的二级索引数 | 同一个数 | 与桶配置一致 |

墓碑与正常值共享结构这一点很关键：它让 memtable、commitlog、段文件三处不需要为删除单独设计一套格式，只需要多读一个布尔位。代价是所有读取点都必须记得检查这个位——`binarySearchNode.get` 在命中 `tombstone` 节点时调用 `errorFromTombstonedValue`，`segment_replace_strategy.go` 里 `segment.get` 在解析段内节点时同样调用它。

### 错误哨兵与带时戳的错误

`entities/lsmkv/errors.go` 把「不存在」与「已删除」分成两个哨兵，并提供一组判别函数：

```go
var (
    NotFound = errors.New("not found")
    Deleted  = errors.New("deleted")
)

type ErrDeleted struct { deletionTime time.Time }
func (e ErrDeleted) Unwrap() error { return Deleted }
func IsDeleted(err error) bool { ... }
func IsDeletedOrNotFound(err error) bool { ... }
```

三者的关系是：`NotFound` 表示「这个键从头到尾没出现过」；`Deleted` 表示「这个键曾出现，但被墓碑遮蔽」；`ErrDeleted` 是 `Deleted` 的带时间包装，用于需要 LWW 仲裁的路径。`IsDeleted` 用 `errors.Is` 穿透包装，所以裸哨兵与 `ErrDeleted` 都会被识别。读路径用 `IsDeletedOrNotFound` 把二者折叠成「对外不存在」，这是让删除即时生效的核心归一化。

### 一致性视图里的四类组件

`Bucket.Get` 并不直接读单一结构，而是先 `GetConsistentView` 拿一个固定住成员关系的视图，视图里同时持有活动 memtable、刷盘中 memtable（`flushing`）与一组磁盘段。`viewMemtables` 把它们拼成一个有序切片，读路径按「活动→刷盘中→段组」的顺序查。这个顺序解释了为什么删除一写进去就可见：墓碑落在活动 memtable 里，而它是查询的第一站，根本走不到磁盘。

一致性视图还决定了刷盘期间的正确性。当活动 memtable 正在切换成刷盘中、新活动表已经开始接收写入时，视图把两者都固定住，读路径会依次查两张表——即使同一键在新旧表里各有一份，也是先命中的（更新的）那份获胜。墓碑若在新表里，就会短路掉旧表里的旧值。

### 段组里的最新优先裁决

`SegmentGroup` 把磁盘段按新旧排好，最新段在切片末尾。`getWithSegmentList` 从末尾往前扫：

| 命中情况 | 处理 | 原因 |
|---|---|---|
| `err == nil` | 返回值并结束 | 最新段的值遮蔽所有更老段 |
| `lsmkv.IsDeleted(err)` | 返回 `Deleted` 并结束 | 墓碑遮蔽所有更老段 |
| `lsmkv.IsNotFound(err)` | 继续扫前一段 | 这一段没有该键 |

`existsWithSegmentList` 是同一裁决的免载荷版本，只判存在性不取值，用于 `Bucket.Exists` 这类只需回答「在不在」的场景。两条路径对墓碑的处理完全一致，避免出现「按 UUID 查不到、但 Exists 说还在」的自相矛盾。

### 合并器的清理开关

`compactorReplace` 结构体里有两个与墓碑直接相关的字段：`cleanupTombstones` 决定是否丢弃墓碑，`valueTransformer` 决定是否在合并时改写活值（例如剥离被丢弃的向量）。`newCompactorReplace` 把二者都接进构造函数。合并主循环 `writeKeys` 同时打开两个段的游标，按键归并；每当要从任一段写出一个节点前，都先检查 `!(c.cleanupTombstones && lsmkv.IsDeleted(err))`，只有这个条件成立才调用 `writeIndividualNode`。于是「墓碑清理」不是独立的一趟扫描，而是溶进归并主循环的逐条判定。

## 怎么实现的

### 第一步：Shard 层找到对象并取出 docID

`Shard.deleteObject` 先做只读检查与最小哈希树初始化等待，再拿 `asyncReplicationRWMux` 的读锁，把 UUID 转成 16 字节的 `idBytes`，通过 `objectsBucket()` 拿到对象桶并 `defer release()`。接着按 UUID 的哈希槽取 `docIdLock` 里的锁——这个锁池与写入路径共用，保证同一对象的删除与写入不会交叉。

`bucket.Get([]byte(idBytes))` 取出现有对象；若为 `nil` 说明对象本就不存在，直接返回「没删」。这里用的是折叠版 `Get` 而非 `GetErrDeleted`，所以一个已被墓碑遮蔽的对象在这里看起来也是「不存在」，重复删除会安全短路。取到对象后，`storobj.DocIDAndTimeFromBinary` 从二进制载荷里解出 docID 与更新时间——这一步是必须的，因为后续倒排清理与向量索引删除都按 docID 寻址，而不是按 UUID。

### 第二步：LWW 仲裁与两种删除入口

`deleteObject` 有个 `skipIfLocalNewer` 参数。当它为真、且传进来的 `deletionTime` 非零、且本地对象的 `updateTime` 不早于删除时间时，函数直接返回「没删」——这是为了避免一条较旧的修复墓碑覆盖掉较新的本地写入。注释明确指出 `lsmkv` 本身不做时间戳仲裁，这件事必须由分片层做。

随后代码按 `deletionTime.IsZero()` 分叉：零时间走 `bucket.Delete(idBytes, withSecondary)`，非零时间走 `bucket.DeleteWith(idBytes, deletionTime, withSecondary)`。两者都带着 `lsmkv.WithSecondaryKey` 传入的 docID 二级键，确保按 docID 的反查也能看到墓碑。这里的二级键不是装饰：对象桶以 UUID 为主键、docID 为二级键，删除时必须同时遮蔽两条索引路径，否则「按 UUID 查不到、按 docID 还能查到」。

### 第三步：桶把删除变成追加一条墓碑

`Bucket.Delete` 与 `Bucket.DeleteWith` 最终都走到 `active.setTombstone`。桶内的 `active` 是当前 memtable；若桶要求保留删除时间，`DeleteWith` 还会先检查 `keepTombstones`，否则返回错误——因为不带这个开关的桶没有地方存时间戳。

`Memtable.setTombstone` 构造 `segmentReplaceNode{tombstone:true, value:nil}`，先 `commitlog.put(node)` 把删除写进 WAL，再 `m.key.setTombstone` 在红黑树上盖墓碑，最后更新二级键映射与 `netCountAdditions`。`binarySearchTree.setTombstone` 在树为空时主动建一个墓碑根节点，注释解释这是为了把删除传播到磁盘段——即便这个键只存在于旧段、从未出现在当前 memtable，也要留下标记去遮蔽它。重复删除同一键不会新建多个墓碑节点：`binarySearchNode.setTombstone` 命中已有节点时只翻 `tombstone` 位并返回 `wasTombstoned`，源码测试专门覆盖了这一点。

### 第四步：读路径如何把墓碑变成「不存在」

`Bucket.Get` 调 `b.get`；`b.get` 拿一致性视图后转 `getWithConsistentView`。后者遍历 `viewMemtables(view)`，对每个 memtable 调 `getFromMemtable`，它再转到 `Memtable.get`，最终命中 `binarySearchTree.get` → `binarySearchNode.get`。命中墓碑节点时，`errorFromTombstonedValue` 把存下的字节还原成 `ErrDeleted`，它 `Unwrap` 成 `Deleted`。

`getWithConsistentView` 收到这个错误时走 `lsmkv.IsDeleted(err)` 分支，立即返回，不再查任何磁盘段。若所有 memtable 都返回 `NotFound`，才调用 `getFromSegmentGroup` → `SegmentGroup.getWithSegmentList`，它从最新段往前扫，遇到 `IsDeleted` 同样立即返回。两层短路合起来，让墓碑一旦写入就对所有读路径生效——这就是「删除即时可见」的全部机制，没有任何后台任务参与。

### 第五步：跨组件清理的顺序

主桶墓碑写入后，`Shard.deleteObject` 按顺序完成剩余动作。`AppendChangeLogDelete` 把 UUID 与毫秒时间戳记进变更日志，异步复制重放时用它做 LWW 比较——注释强调绝不能用 `time.Now()`，因为目标副本会拿这个日志时间跟本地对象的 `updateTime` 比。`mayDeleteObjectHashTree` 更新哈希树，`cleanupInvertedIndexOnDelete` 清倒排，`WriteWALs` 刷盘，最后 `ForEachVectorQueue` 与 `ForEachGeoQueue` 各调一次 `queue.Delete(docID)`。

这个顺序有两个后果值得记住。其一，墓碑先于向量索引删除写入：在向量队列消费删除任务之前，向量索引里可能还留着这个 docID 的图节点，但对象桶已经查不到它了——上层查询通常用对象桶结果过滤向量命中，所以不会把幽灵对象返回。其二，WAL 刷盘在墓碑写入之后、向量删除之前，保证进程崩溃后重启至少能从日志恢复墓碑，对象不会「删了又活过来」。

### 第六步：合并窗口里墓碑怎么被清掉

段组合并由 `segment_group_compaction.go` 调度。它先算出 `cleanupTombstones := !sg.keepTombstones && pair[0] == 0`——`pair[0]` 是参与合并的左段下标，只有零（最老段）才允许清理。这个布尔被传给各策略的合并器构造函数。`compactorReplace` 的 `do` 方法先写占位头，再调 `writeKeys` 归并两路段流，最后写索引与校验和。

`writeKeys` 同时打开 `c1`（较老段）与 `c2`（较新段）的游标，每次比较两者的 `primaryKey`：相等时取 `c2` 的值（replace 策略下新段获胜），并在 `!(c.cleanupTombstones && lsmkv.IsDeleted(err2))` 成立时才写出节点；不等时按键序决定写哪一段的节点，同样先过清理判定。所以对同一个键，若 `c2` 是墓碑且允许清理，这个键在新段里既不写旧值也不写墓碑——它彻底消失。若不允许清理（比如左段不是最老段），墓碑会被照原样写进合并段，继续遮蔽更早段里的值，直到某次它成为最老段的一部分才被清掉。

### 第七步：为什么墓碑要留到最老段才清

这是整页最容易被误读的一处。假设三段里都有键 `K`：段 0 有值 `V0`，段 1 有墓碑 `T`，段 2 有值 `V2`。读路径从段 2 往前扫，先命中 `V2`——等等，这跟直觉相反。实际上 replace 策略下段号越大越新，`V2` 应该遮蔽墓碑。但真实场景里墓碑总是在最新段：删除发生在 `V0` 之后，所以墓碑在段 2，读路径先命中墓碑并返回删除。合并时若把段 1 与段 2 合并（左段下标 1，非最老），墓碑必须保留，因为更老的段 0 里还有 `V0` 等着被遮蔽；只有当段 0 也参与进来、成为合并的左段（`pair[0] == 0`）时，才能确定「前面再没有更早的段了」，墓碑与 `V0` 才能一起丢弃。这条约束是墓碑生命周期的核心，也是 `keepTombstones` 开关存在的原因——有些桶（比如依赖墓碑做跨段位图遮蔽的倒排桶）需要长期保留墓碑，就把它打开。

## 一次操作里数据怎么变

一次完整的「写入对象→删除对象→查询→段合并」流程，只看几个关键状态：

| 步 | 动作 | memtable 中该键 | 磁盘段 | `Bucket.Get` 结果 |
|---|---|---|---|---|
| 0 | 写入对象 | 值 `V`（`tombstone=false`） | 空 | 返回对象二进制 |
| 1 | 刷盘 | 空（已切换为 flushing 并落段） | 段 0 有 `V` | 返回对象二进制 |
| 2 | `DeleteObject` | 墓碑 `T`（`tombstone=true`，带 docID 二级键） | 段 0 有 `V` | 返回 `nil`（不可见） |
| 3 | 再次刷盘 | 空 | 段 0 有 `V`，段 1 有 `T` | 返回 `nil` |
| 4 | 合并段 0+1（允许清理） | 空 | 段 01 无该键 | 返回 `nil` |

第 2 步是「即时不可见」的分界点：墓碑只在内存里，磁盘上旧值还在，但读路径第一站就命中墓碑并返回 `Deleted`，`Bucket.Get` 折叠成 `nil`。第 4 步是「空间回收」的分界点：合并器从段 0 读出 `V`、从段 1 读出 `T`，因为 `cleanupTombstones` 为真且 `T` 是删除，两者都不写进新段——物理字节在这一刻才真正消失。

### 三次查询看到的同一把键

在上表第 3 步之后，用三种入口查同一 UUID，结果一致但路径不同。`Bucket.Get` 折叠错误返回 `nil`；`Bucket.GetErrDeleted` 保留 `ErrDeleted`，调用方可以读出删除时间；`Bucket.Exists` 走 `existsWithConsistentView` → `existsWithSegmentList`，遇到 `IsDeleted` 同样返回「不存在」。三者共享同一套 memtable→段组的裁决顺序，不会出现入口之间语义漂移。

### 二级键上的墓碑

删除时传入的 docID 二级键让 `GetBySecondary` 也能看到墓碑。`Memtable.getBySecondary` 先查 `secondaryToPrimary[pos]` 映射找到主键，再对主键调 `m.key.get`；由于主键已经盖了墓碑，这里同样返回 `Deleted`。段侧 `getBySecondaryWithSegmentList` 逐段查二级索引，遇到 `IsDeleted` 立即返回。这条路径对倒排清理很关键：倒排帖子列表按 docID 寻址，如果二级键上没有墓碑，清理前的并发读仍可能从二级路径捞到旧对象。

### 合并被推迟时会发生什么

若段一直有活跃读者，`SegmentGroup` 的维护锁会推迟合并，墓碑就长期留在桶里。这段时间里读路径每次都要多命中一个墓碑节点并做错误判定，写路径继续追加新墓碑。这是一笔可接受的开销：墓碑节点很小（只有键、二级键与几个标志位），相比重写整段，跳过几个节点的成本可以忽略。真正需要关注的是墓碑堆积导致段数变多、布隆过滤器与稀疏索引变多——这时段组合并的收益反而更大，调度会优先挑相邻小段合并。

## 关键取舍

### 取舍一：追加墓碑而不是原地删除

原地擦除需要改写段文件中部的字节并重算稀疏索引与校验和，段是不可变的，代价接近重写整段。追加墓碑只需在 memtable 里插一个节点并写一条 WAL 记录，成本恒定。换来的是读路径多一层判定、墓碑在合并前占空间。**用「读放大与延迟回收」换掉了「写放大与即时物理删除」**，这对写多读少、且有合并窗口的对象存储是合算的。

### 取舍二：可见性与回收彻底解耦

删除的即时性完全由内存墓碑保证，不依赖任何后台任务；空间回收完全由段合并决定，不阻塞删除返回。这让两者可以独立优化：删除路径只关心如何最快盖墓碑，合并路径只关心如何挑段与归并。代价是两个机制之间只有「墓碑格式」这一层间接耦合，排障时要跨两层看——「查不到」不等于「字节没了」，「字节还在」也不等于「还能查到」。

### 取舍三：`keepTombstones` 把清理时机交给桶

不是所有桶都能在合并时丢墓碑。倒排桶靠墓碑在各段间做位图遮蔽，丢早了会让旧段里的帖子重新可见。`keepTombstones` 让这类桶保留墓碑，把清理决策从「全局规则」降为「每桶配置」。派生布尔 `!sg.keepTombstones && pair[0] == 0` 把两个独立条件合成一个开关，传进所有策略合并器，避免每个合并器各写一套判断。代价是配置项增加到两个维度，且「什么时候能清」变成需要看段下标才能回答的问题。

### 取舍四：分片层做 LWW，桶只做遮蔽

`lsmkv` 不知道时间戳仲裁，它只看墓碑在不在。`Shard.deleteObject` 用 `skipIfLocalNewer` 与 `deletionTime` 在分片层补上这层语义，避免旧的修复墓碑覆盖新写入。这让桶保持简单（只需一个 `tombstone` 位），但把一致性判断的责任推给了上层——任何绕过 `deleteObject` 直接调 `Bucket.Delete` 的路径都会丢掉 LWW 保护。

## 边界与常见误解

**误解一：以为删除会把磁盘上的对象字节立即抹掉。** 不会。删除只在活动 memtable 里追加一条墓碑，旧值仍在磁盘段里，直到某次满足清理条件的合并才一起丢弃。`Bucket.Get` 返回 `nil` 只代表「逻辑上不可见」。

**误解二：以为 `Bucket.Get` 的 `nil` 返回值意味着「这个键从来没存在过」。** 它把 `Deleted` 与 `NotFound` 折叠成同一个结果。要区分二者得用 `GetErrDeleted`，它保留 `ErrDeleted`，能读出删除时间。

**误解三：以为墓碑在任意一次段合并时都会被清掉。** 只有 `!keepTombstones` 且参与合并的左段是最老段（下标 0）时才清。合并两个较新的段时墓碑必须保留，否则更老段里的旧值会重新可见。

**误解四：以为 `deleteObject` 只动对象桶。** 它还清倒排、写变更日志、更新哈希树、刷 WAL、投递每个向量与 geo 队列的删除任务。漏掉任何一处都会留下「主桶查不到、旁索引还能命中」的幽灵引用。

**误解五：以为重复删除会报错或产生多条墓碑。** 对象桶 `Get` 查不到就返回「没删」，`binarySearchNode.setTombstone` 命中已有墓碑只翻标志位。删除是幂等的，重试只会再盖一层标记，不会删除两次。

**误解六：以为较旧的修复墓碑可以覆盖较新的本地写入。** 不行。`deleteObject` 的 `skipIfLocalNewer` 在 `deletionTime` 非零且本地 `updateTime` 不早于它时会跳过删除，这是分片层的 LWW 保护——桶本身不提供这个能力。

**误解七：以为 `Exists` 与 `Get` 对墓碑的判断不同。** 两者都走 memtable→段组的同一裁决顺序，`isDeleted` 分支都立即返回「不存在」。`Exists` 只是不读载荷，语义完全一致。

## 源码落点

| 路径 | 符号 | 本文对应作用 |
|---|---|---|
| `adapters/repos/db/shard_write_delete.go` | `DeleteObject` / `deleteObject` | 删除入口，取 docID 并串起跨组件清理 |
| `adapters/repos/db/shard_write_delete.go` | `cleanupInvertedIndexOnDelete` | 清掉倒排中指向该 docID 的帖子 |
| `adapters/repos/db/lsmkv/bucket.go` | `Get` / `GetErrDeleted` | 折叠或保留删除错误的两种读入口 |
| `adapters/repos/db/lsmkv/bucket.go` | `getWithConsistentView` | memtable→段组的两层短路裁决 |
| `adapters/repos/db/lsmkv/memtable.go` | `setTombstone` | 构造墓碑节点，先写日志再改内存树 |
| `adapters/repos/db/lsmkv/binary_search_tree.go` | `setTombstone` / `tombstone` | 空树也插入墓碑节点以传播到磁盘 |
| `adapters/repos/db/lsmkv/segment_group.go` | `getWithSegmentList` | 最新段优先、遇墓碑立即返回 |
| `adapters/repos/db/lsmkv/compactor_replace.go` | `cleanupTombstones` / `writeKeys` | 合并时逐条跳过墓碑与旧版本 |
| `entities/lsmkv/errors.go` | `ErrDeleted` / `IsDeletedOrNotFound` | 带时戳的删除错误与统一判别 |

## 参考

- [Weaviate 官方仓库：LSMKV 存储实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)：`Bucket`、`Memtable`、`SegmentGroup` 与合并器的源码。
- [Weaviate 文档：对象删除与一致性](https://docs.weaviate.io/weaviate/manage-objects/delete)：删除 API 的对外语义与副本一致性说明。
- [LSM Tree 墓碑与压缩机制综述](https://www.cs.umb.edu/~poneil/lsmtree.pdf)：墓碑为何在 LSM 树中承担逻辑删除与延迟回收的职责。

## 与主核 / AI 的关系

主核 `engine/db/` 的 WAL 与 MVCC 同样把「删除可见性」与「物理回收」分开，但用了显式事务与版本链，而 Weaviate 用的是桶级墓碑与段合并。对照这一页，五条工程启示：

1. **逻辑删与物理删要显式分层。** 删除 API 的承诺应该只覆盖可见性，空间回收交给后台窗口；把两者绑在一起会让一次删除背上重写整段的延迟。
2. **墓碑是跨层契约。** memtable、WAL、段文件、合并器都必须理解同一个墓碑位；任何一层漏掉检查，就会让已删数据从那条路径重新出现。给 agent 设计删除机制时，要把「所有读路径都检查墓碑」做成不可绕过的入口，而不是约定。
3. **判别的归一化要集中。** `IsDeletedOrNotFound` 把多种错误形态折叠成一种对外语义，避免每个调用方各写一套判断。分散的判别是语义漂移的温床。
4. **清理时机是配置，不是常量。** `keepTombstones` 与段下标的组合决定了墓碑能否被清，这类「何时回收」的策略应当显式化，而不是藏在某个函数的默认行为里。
5. **跨组件删除要记录可仲裁的时间。** 变更日志里的删除时间绝不能用本地当前时间，否则副本 LWW 比较会颠倒先后。分布式删除里，时间戳是可验证的因果，不是装饰。
