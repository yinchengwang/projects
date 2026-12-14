---
project: weaviate
feature: set-strategy-roaring-bitmap
title: Set 策略与 RoaringSet：集合的位图增量存储与分层折叠
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/bucket_roaring_set.go
    symbols: [RoaringSetAddOne, RoaringSetRemoveOne, RoaringSetAddList, RoaringSetAddBatch, RoaringSetGet, checkRoaringSetKey, RoaringSetBatchEntry]
  - path: adapters/repos/db/lsmkv/memtable_roaring_set.go
    symbols: [roaringSetAddList, roaringSetAddBatch, roaringSetRemoveList, roaringSetGet, roaringSetAdjustMeta, roaringSetAddCommitLog]
  - path: adapters/repos/db/roaringset/doc.go
    symbols: [Package, BitmapLayers, BitmapLayer]
  - path: adapters/repos/db/roaringset/layers.go
    symbols: [BitmapLayer, BitmapLayers, Flatten, LayerMerger, Add, Merge, Compacted, LenInBytes]
  - path: adapters/repos/db/roaringset/binary_search_tree.go
    symbols: [BinarySearchTree, Insert, Get, SizeInBytes, FlattenInOrder, Count]
  - path: adapters/repos/db/roaringset/serialization.go
    symbols: [SegmentNode, Additions, Deletions, AdditionsCloneToBuf, AdditionsUnlimited]
  - path: adapters/repos/db/roaringset/serialization_list.go
    symbols: [SegmentNodeList, Additions, Deletions, Len]
  - path: adapters/repos/db/lsmkv/segment_roaring_set_strategy.go
    symbols: [roaringSetGet, roaringSetMergeWith]
  - path: adapters/repos/db/roaringset/helpers.go
    symbols: [BitmapFactory, GetBitmap, NewBitmap, RemoveIds]
---

# Set 策略与 RoaringSet：集合的位图增量存储与分层折叠

## 先讲个场景

过滤查询有一个很朴素的需求:「属性 city = 'Shanghai' 的对象有哪些?」答案是一组 docID。如果把这些 docID 存成一串普通列表,每次写对象都要把列表读出来、追加一个编号、再写回去;一百万个对象里加一个,就要重写一百万个编号——这就是读改写带来的写放大。Roaring 位图能高效表示「一个整数集合」,但直接在 LSM 桶里存一整张位图同样有麻烦:位图是整体的,加一个 ID 就得把整张位图取出、修改、写回。

Weaviate 的 `RoaringSet` 策略给出第三条路:把位图当成 LSM 原生的数据类型。每次写入不是修改「那张位图」,而是往当前 memtable 里追加一条增量——「给键 city=Shanghai 加一个 docID 7」或「删掉 docID 7」。WAL 记下这条增量,memtable 攒够了刷成段,段里每层只装这一时间窗内的增删。读的时候再把所有层按时间顺序折叠成一张最终位图。这样写始终是一次追加,读则享受位图压缩与位运算的速度。

这个策略支撑的东西很实在:倒排索引的帖子列表、等值/范围过滤产生的 allow list、以及 `BitmapFactory` 提供的「全体 docID」预填充位图,都靠它。它也是下一页 `RoaringSetRange` 的基础——范围查询是在这层位图之上再按整数区间切分。理解这一页,才能理解为什么 Weaviate 的过滤能在千万级对象上返回位图而不是遍历全部对象。

这一页盯住三件事:位图在段里以什么形态落盘、增量层怎么折叠成最终集合、以及稀疏与稠密集合为什么能在同一套结构下都省空间。

<figure class="wiki-viz" data-viz="weaviate-roaring-container-layout" data-kind="struct-layout" data-title="Roaring 位图按容器分段的存储布局"></figure>

## 一句话职责

`Bucket.RoaringSetAddList` / `RoaringSetRemoveList` 把一组 docID 的增删写进 memtable 的 `BinarySearchTree` 与 WAL,段里以 `SegmentNode` 的序列化和增量位图落盘;读时 `BitmapLayers.Flatten` 按「先加后删、层层折叠」的规则把各层 `BitmapLayer` 合成一张 `*sroar.Bitmap`,`BitmapFactory.GetBitmap` 再从预填充位图克隆出全集供过滤取反。

## 机制是什么

### 「持久位图」而不是「位图的持久存储」

`roaringset/doc.go` 把这个策略的目标讲得很直白:它本质上是一个可以增量更新的持久化 Roaring 位图。对比两条常规路径——Lucene 把帖子列表放磁盘、查询时转位图,初次转换 9000 万个 ID 要 3.5 秒;把整张位图塞进普通 LSM 则每次更新都要读改写 10.5MB,写放大不可接受。Weaviate 的解法是让 LSM 原生理解位图:每层只存这一时间窗的 delta,读时折叠、后台合并。写快与读快不再互斥。

### 位是「增删两层」,不是「同一个集合的快照」

每一层是一个 `BitmapLayer`,只有两个字段:`Additions` 和 `Deletions`,都是 `*sroar.Bitmap`。源码明确规定二者互斥:同一层里一个元素要么算新增、要么算删除,不能同时。memtable 的插入逻辑负责维护这条不变量——加入一个元素时先清掉它之前在本层的删除,删掉一个元素时先清掉它之前在本层的加入。于是每一层都是「净增量」,不存在同一层里自相矛盾的记录。

`BitmapLayer` 的方法都围绕这个语义:`Clone` 复制两侧、`Compacted` 回收容器松弛空间、`LenInBytes` 统计两侧缓冲区字节数、`CloneIfWithin` 在预算内克隆。注意 nil 与「已分配的空位图」的区别:注释明确 nil 表示这一侧什么都没有,而 `sroar.Bitmap.Compacted` 对 nil 接收者会返回已分配的空位图,所以 `Compacted` 要逐侧判断保留 nil。

### 读时折叠:先层的加,后层的删

`BitmapLayers.Flatten` 是整个策略的读路径核心。它把第一个层次(按时间最早)的 `Additions` 当作初始状态,之后逐层做 `merged.AndNotConc(layer.Deletions).OrConc(layer.Additions)`:先删、后加。顺序至关重要——若第 2 层删了 X、第 3 层又加了 X,最终 X 必须存在(先删后加);反过来第 2 层加、第 3 层删,最终 X 必须不存在。逐层折叠天然保留了这种「删了再加回来」的时间语义,一次性 union 所有 additions、一次性 subtract 所有 deletions 做不到。

`LayerMerger` 是同一逻辑的流式版本:调用方从磁盘层到刷盘中的 memtable 再到活跃 memtable 依次 `Add`,内部维护同一个累加器,避免构造 `[]BitmapLayer`。合并路径则不同:`BitmapLayers.Merge` 把相邻两层合成一层,但保留 `Additions` 与 `Deletions` 两侧分开——因为参与合并的不一定是最早的段,第 3、4 段的删除可能针对第 1、2 段加入的元素,过早折叠会丢掉这个信息。

### WAL 与段里存的是列表,不是位图

一个容易搞混的点是:memtable 在内存里用位图,但 WAL 和刷盘节点用的是 `SegmentNodeList`——存 `[]uint64` 而不是序列化位图。注释给出理由:索引期不必为每个 WAL 写入创建 roaring 位图,更快;磁盘上也只存整数列表而非位图,更小。位图只在读取时从节点字节里直接构造(零解码步骤)。这是一种「写侧用省事的表达、读侧用高效的表达」的分工。

WAL 节点先 `NewSegmentNodeList(key, additions, deletions)` 再 `commitlog.add`;内存树则 `roaringSet.Insert(key, Insert{Additions:..., Deletions:...})`。`roaringSetAdjustMeta` 直接把树的 `SizeInBytes()` 读回 `m.size`——注释强调这是该策略下 `m.size` 的唯一写入者,这样两者不会漂移。树的 `SizeInBytes` 统计节点结构加已分配的空位图缓冲,注释也诚实指出它会漏掉位图倍增时未用的那一半堆空间。

### 容器与压缩:稀疏稠密都能省

Roaring 位图把 64 位 ID 按高位切成容器(weaviate 依赖的 `sroar` 实现里,容器内部按稀疏程度采用数组或位图表示),容器级别的选择让稀疏集合与稠密集合都不用付出对方的成本。weaviate 自己不实现容器算法,它依赖 `sroar.Bitmap` 的序列化字节,并且刻意做到「无解码步骤」:`SegmentNode.Additions` 直接从节点内部的字节切片构造位图,共享内存;`AdditionsCloneToBuf` 把位图克隆到池化缓冲,适合跨越锁或压缩窗口使用的场景;`AdditionsUnlimited` 复用整个节点缓冲(之后对位图的修改会写回节点缓冲,但其它字段已不再使用,所以安全)。

`BitmapFactory` 提供反向能力:它用 `sroar.Prefill` 造一张覆盖 `[0, count)` 的预填充位图, `GetBitmap` 时如果当前 docID 上限还在覆盖范围内就直接克隆,否则写锁扩容 `FillUp` 到 `count + defaultIdIncrement`(1024)再克隆,最后 `RemoveRange` 裁掉多出来的部分。`Remove` / `RemoveIds` 从预填充位图里擦除已删 ID。这样「不匹配过滤」「NotEquals」这类需要全集取反的查询,就不必现造一张千万位的位图。

<figure class="wiki-viz" data-viz="weaviate-roaring-layer-state" data-kind="collection-state" data-title="位图增量层此刻包含的整数集合状态"></figure>

## 数据结构长什么样

### `BitmapLayer` 的两侧

一个 `BitmapLayer` 就是某一时刻、某个键、某一层的净变化:`Additions` 是要加进集合的 ID 位图,`Deletions` 是要从集合里去掉的 ID 位图。两侧互斥这一条由 memtable 写入维护,读侧只管按「先删后加」折叠。`layers.go` 的注释还强调一个细节:层是「持有即赋值、从不清除」的——某个节点的 `Additions` 第一次写时创建,之后再写只会继续往里加,不会被清空;因此按值持有的 `BitmapLayer` 在底层位图被后续写入改变后会「变陈旧」,调用方若要把层留到以后用必须 `Clone`。

### `SegmentNode` 的字节布局

段里的节点是一个自描述的字节块:前 8 字节是整个节点长度,供游标定位下一个节点;接着 8 字节是 additions 位图的长度和位图字节;再 8 字节是 deletions 位图的长度和位图字节;最后 4 字节是主键长度和主键。所以一个节点内嵌两张完整的序列化位图,外加主键。`Additions()` 在长度为 0 时返回 nil——调用方要么自己补一张空位图,要么用 `AdditionsUnlimited`。`Len()` 让连续节点可以背靠背存放,游标通过「当前偏移 + Len」跳到下一个节点。

### `SegmentNodeList` 的字节布局

WAL 与刷盘路径用的 `SegmentNodeList` 几乎同样的布局,但把位图换成 `[]uint64`:8 字节节点长度、8 字节 additions 字节长度、additions 整数列表、8 字节 deletions 字节长度、deletions 整数列表、4 字节主键长度、主键。`Additions()` 把字节切成 8 字节一组、批量复制到 `[]uint64`。这就是「WAL 阶段不做位图编码」的物理体现。

### `BinarySearchTree` 的内存形态

memtable 里,键到 `BitmapLayer` 的映射由 `BinarySearchTree` 持有:红黑树节点 `BinarySearchNode{Key, Value: BitmapLayer, left, right, parent, colourIsRed}`。`Insert` 忽略「增删都为空」的写入——注释说这样的节点会被计入大小却永远不会被重放出来,所以直接拒绝。`Get` 返回位图的副本,防止调用方在返回后与并发写入互相干扰。`FlattenInOrder` 按中序产出有序的节点浅拷贝,供刷盘使用。`Count` 只增不减(没有删除节点的路径)。

### 三张图对应的三组结构视角

容器布局图看的是「一张位图内部如何按高位分段、按密度选表示」;集合状态图看的是「某一层此刻的增删位图里有哪些 ID」;空间图看的是「稀疏与稠密两种集合在同一套结构下的字节占用比例」。三者分别对应位图编码、增量语义、压缩效果,共享同一个「按层折叠」的大框架。

## 怎么实现的

### 第一步:入口校验与 nil 键拒绝

`Bucket.RoaringSetAddOne` / `RoaringSetRemoveOne` / `RoaringSetAddList` / `RoaringSetAddBatch` 都先 `CheckStrategyRoaringSet(b.strategy)`,再 `checkRoaringSetKey(key)`。后者只拒绝 nil 键——注释解释 nil 键在 RoaringSet 桶里有特殊含义:它是 memtable 游标遍历的结束标志,若真存进去,刷盘会把它当作结尾、只写出一个空头段并删掉 WAL。这是「nil 不是合法数据,而是控制标记」的典型案例。

### 第二步:构造 WAL 节点

`roaringSetAddList` 先检查 values 非空,再用 `roaringset.NewSegmentNodeList(key, values, []uint64{})` 构造 WAL 节点。`roaringSetRemoveList` 则把 additions 传空、deletions 传实际值。`RoaringSetAddBatch` 在锁外预先构造好所有节点,注释写明这是为了缩短临界区;若某个 entry 的 values 为空,它的节点保持 nil、循环时跳过。

### 第三步:拿锁、写日志、更新内存树

`m.Lock()` 之后先 `roaringSetAddCommitLog(node)`:它把 `writesSinceLastSync` 置 true——注释强调要在 `add` 之前置,这样崩溃造成的半截记录也会强制 sync,否则一个从未置位的桶永远不会被 fsync 与切换。日志成功后 `m.roaringSet.Insert(key, Insert{Additions: values})` 更新内存红黑树,最后 `roaringSetAdjustMeta()` 把树的总字节数读回 `m.size` 并在非空时 `updateDirtyAt`。

### 第四步:读路径合并各层

`Bucket.RoaringSetGet(ctx, key)` 从一致视图收集磁盘各段、刷盘中 memtable、活跃 memtable 对同一键的层,逐层调用 `roaringSetGet` / `roaringSetMergeWith`。最老段的 `roaringSetGet` 只读 `Additions`——注释说它只运行在最早持有该键的段上,那里的墓碑遮不住任何更老的东西;后续段用 `roaringSetMergeWith` 做 `additions.AndNotConc(deletions).OrConc(additions)`,即「先删后加」。这与 `BitmapLayers.Flatten` 的循环是同一个语义,只是分段实现。

### 第五步:位图的零解码读取

段的 `roaringSetGet` 按 `useBloomFilter` 先查布隆过滤器,未命中直接 `NotFound`;`index.GetOffsets(key)` 定位节点区间;mmap 路径用 `segmentNodeFromBufferMmap` 拿到节点后 `AdditionsCloneToBuf(bitmapBufPool)` 克隆到池缓冲;pread 路径用 `segmentNodeFromBufferPread` 拿到节点缓冲并 `AdditionsUnlimited()`。若节点只有删除没有加入,`Additions()` 返回 nil,这时要新建一个空位图作为累加器基底,并立即释放节点缓冲。

### 第六步:折叠成最终集合

无论走 `Flatten` 还是 `LayerMerger`,折叠规则都一样:第一层的 additions 作为基底(若第一层只有删除,基底为空),之后每层先 `AndNotConc` 删掉本层 deletions 命中的 ID,再 `OrConc` 加上本层 additions。`sroar` 的并发方法通过 `maxConc` 参数控制并行度,读路径传每查询预算 `concurrency.BudgetFromCtxCapped`,后台合并传 `concurrency.SROAR_MERGE`。

### 第七步:合并段时保留两侧

`BitmapLayers.Merge` 只接受恰好两层:additions = 左加 − 右删 + 右加;deletions = 左删 − 右加 + 右删。两侧分别保留,不折叠成一张最终位图。原因注释写得很清楚:参与合并的段不一定是最早的段,第 3、4 段里的删除可能针对第 1、2 段加入的 ID,提前折叠会永久丢掉这个负向信息。合并器合并相邻层后, deletions 只在遇到真正的最老段时才会被丢弃。

### 第八步:全集位图的获取与裁剪

`BitmapFactory.GetBitmap` 先从 `countGetter()` 拿「曾经分配过的 docID 数(不含)」。`count <= prefilledMaxId` 时只读锁内克隆预填充位图;否则升级写锁、二次检查后 `FillUp(count + defaultIdIncrement)`。最后 `RemoveRange(count, prefilledMaxId+1)` 裁掉预填充多出来的 ID,保证返回的位图恰好是 `[0, count)`。这个「先多填、再裁剪」的做法让克隆命中率很高,扩容只在 docID 增长越过水位时发生。

## 一次操作里数据怎么变

以「给属性 city=Shanghai 加 docID 7,随后删掉 docID 3」为例。第一刻,`RoaringSetAddList(["Shanghai"], [7])` 构造一个 WAL 节点,`roaringSetAddCommitLog` 把 `writesSinceLastSync` 置位并写日志,然后 `BinarySearchTree.Insert` 把 7 加进该键的 `Additions` 位图——注意 7 若本层此前被删过,插入路径会先把那个删除从本层清掉,保证两侧互斥。

第二刻,`RoaringSetRemoveList(["Shanghai"], [3])` 再写一个节点,`Insert` 把 3 放进 `Deletions`,同时若本层此前加过 3 就清掉那个加入。此刻 memtable 里这个键的层是「加 {7}、删 {3}」。`roaringSetAdjustMeta` 从树的总字节数刷新 `m.size`,可能触发刷盘阈值。

第三刻,查询 `RoaringSetGet("Shanghai")`。它拿一致视图,按从老到新的顺序读每层的 `BitmapLayer`。最老段的 additions 作为起点,后续每层先删后加。若第 1 层加了 {3,5}、第 2 层删了 {3}、第 3 层(活跃 memtable)加了 {7},折叠结果就是 {5,7}——3 被删除后没有再加回来。读者看到的是一张干净的位图,完全不知道背后有三层增量。

第四刻,memtable 刷盘时 `FlattenInOrder` 把层的浅拷贝按中序交给刷盘器,写成 `SegmentNodeList`;段攒够后 `roaringset.NewCompactor` 合并相邻两层为一段,两侧分开保留。若某次过滤需要「非 Shanghai」的对象,`BitmapFactory.GetBitmap` 返回 `[0, count)` 的全集位图,调用方 `AndNot` 掉 `RoaringSetGet` 的结果即可。增删就这样从 WAL 走到内存、走到段、折叠进查询结果,又在合并里被压实。

再看一个把「两侧分开」必要性放大到极致的场景:假设 docID 3 在第 1 段被加入,第 2 段被删除,第 3 段又被加入。若在合并第 2、3 段时把它们直接折叠成一张「最终集合」{3},就会丢掉「第 2 段曾删过 3」这条信息;而第 1 段还留在磁盘上、仍贡献着它对 3 的加入。读时第 1 段的加 {3} 与新合并段的最终集合 {3} 并起来,结果仍是 {3},这次恰好没出错。但若第 3 段加入的是另一个 ID、而第 2 段删除的 3 来自第 1 段,折叠后的「最终集合」里没有 3 的删除,读时第 1 段那条陈旧的加就复活了。`BitmapLayers.Merge` 保留两侧,正是为了让这种跨段删除继续生效:合并后 deletions 仍含 {3},读时再次 AndNot 就能压住第 1 段的旧加。

最后把「可见性」这条线也走一遍。写入 `roaringSetAddList` 返回之后,新 ID 已在 WAL 与内存树里,下一次 `RoaringSetGet` 的一致视图只要包含活跃 memtable,就能通过 `roaringSetMergeWith` 把这一层的 additions 折进结果——段还没生成,查询已经能看到。崩溃后内存树丢失,`commitlogger_parser_roaring_set.go` 按 `SegmentNodeList` 的增删列表重放各键的层,重建同一份增量。WAL、内存树、段这三处用不同形态存着同一批增删:列表、位图、序列化位图;零解码读取与逐层折叠把它们重新拼成一张干净的最终集合。

<figure class="wiki-viz" data-viz="weaviate-roaring-space-scale" data-kind="space-scale" data-title="稀疏与稠密集合下位图占用比例的空间图"></figure>

## 关键取舍

**增量追加 vs 读时折叠**:写侧永远追加 delta,不读改写整张位图,写放大极低;代价是读时要跨层折叠。`Flatten` 的逐层 AndNot/Or 与零解码读取把这个代价压到「几层位运算」,但层数多时仍有成本,所以要有后台合并把层数压下来。

**两侧分开 vs 提前折叠**:合并时保留 Additions 与 Deletions 两侧,而不是算出最终集合。这多存了一点字节,却保住了「较新段删除较老段元素」的信息;若提前折叠,这种跨段删除会永久丢失,查询结果会错。

**WAL 用列表 vs 内存用位图**:`SegmentNodeList` 存整数列表,索引期不做位图编码、磁盘体积更小;位图只在读取时从字节直接构造。这是「写路径轻、读路径重」的有意分工,和 LSM 的整体哲学一致。

**预填充全集 vs 现造位图**:`BitmapFactory` 用一张预填充位图反复克隆,让「全集取反」只需一次克隆加一次裁剪,扩容只在 docID 越过水位时发生。代价是这张预填充位图本身占内存,且 `RemoveIds` 需要维护它与真实删除的一致性。

## 边界与常见误解

- **误解:一个段里存的是「那一刻的完整集合」**。不是。每层只存该时间窗的增删 delta,完整集合要读时折叠所有层(`BitmapLayers.Flatten`)。

- **误解:同一层里一个 ID 既算新增又算删除**。不可能。`BitmapLayer` 的两侧互斥由 memtable 插入维护:加元素先清本层删除,删元素先清本层新增。

- **误解:合并两段时直接算出最终位图**。不会。`BitmapLayers.Merge` 保留两侧分开,因为较新段的删除可能针对较老段加入的元素,提前折叠会丢信息。

- **误解:nil 键是一合法的空集合键**。不是。`checkRoaringSetKey` 明确拒绝 nil:它是 memtable 游标遍历的结束标记,存进去会让刷盘提前终止并删掉 WAL。

- **误解:`BitmapLayer.LenInBytes` 等于实际堆占用**。不完全。`BinarySearchTree.SizeInBytes` 的注释指出,位图按倍增扩容时 `LenInBytes` 只报已用的一半,会漏掉近一半堆空间;它统计的是节点结构加已分配缓冲,是一个上界近似而非精确值。

- **误解:段里的节点直接存序列化位图**。分两处看:内存树与段节点 `SegmentNode` 存的是 `sroar.Bitmap` 的序列化字节(零解码读取);WAL 与刷盘路径用的 `SegmentNodeList` 存的是 `[]uint64` 整数列表,不编码位图。把两者混为一谈,就会误判「WAL 里也有位图」。

- **误解:合并层时可以直接算出最终集合**。`BitmapLayers.Merge` 强调只接受恰好两层,并把 additions、deletions 两侧分开算:较新段的删除可能针对较老段加入的元素,提前折叠成一张最终位图会丢失负向信息,查询时旧加就会复活。

- **误解:`GetBitmap` 返回的就是当前存活的 docID 全集**。不是。它返回 `[0, count)` 的半开区间,其中 `count` 是「曾分配过的 docID 数(不含)」,删除不会让它变小;已删的 ID 要靠 `RemoveIds` 从预填充位图里擦除,调用方再做 `AndNot`。

## 源码落点

策略入口在 `adapters/repos/db/lsmkv/bucket_roaring_set.go`(`RoaringSetAddList`/`RoaringSetRemoveList`/`RoaringSetGet`),memtable 在 `memtable_roaring_set.go`;位图语义在 `adapters/repos/db/roaringset/` 下:`doc.go` 讲动机、`layers.go` 讲折叠、`binary_search_tree.go` 讲内存树、`serialization.go` 与 `serialization_list.go` 讲两种节点布局、`helpers.go` 讲 `BitmapFactory`、`compactor.go` 讲合并;段的读取合并在 `adapters/repos/db/lsmkv/segment_roaring_set_strategy.go`。这些路径都在 `adapters/repos/db/` 下,与 f13–f20 的 LSM 系列同源。

## 参考

- [Weaviate RoaringSet 包设计说明](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/roaringset)
- [Roaring Bitmap 原始论文](https://arxiv.org/abs/1402.6407)
- [sroar：Weaviate 使用的序列化 Roaring 位图实现](https://github.com/weaviate/sroar)

## 与主核 / AI 的关系

RoaringSet 是倒排与过滤的底座:属性等值过滤产生的候选位图、`BitmapFactory` 提供的全集取反,以及倒排帖子列表都以它为存储形态。往上,倒排搜索器(见 c01/c02)用位图做候选生成,BM25 在候选集上打分,混合检索再把关键词路与向量路融合。对 AI 侧而言,位图策略保证了「过滤条件能先于向量搜索缩小候选池」——没有它,带过滤的语义检索只能全量扫描后再逐条判断,延迟会随库规模线性增长。
