---
project: weaviate
feature: roaring-set-range-query
title: RoaringSetRange：按整数区间存位图与范围候选查询
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/bucket_roaring_set_range.go
    symbols: [RoaringSetRangeAdd, RoaringSetRangeRemove, ReaderRoaringSetRange, rangeableServesFromMemory, readerRoaringSetRangeFromSegments, readerRoaringSetRangeFromSegmentInMemo, RebuildRangeableSegmentInMemory]
  - path: adapters/repos/db/lsmkv/memtable_roaring_set_range.go
    symbols: [roaringSetRangeAdd, roaringSetRangeRemove, roaringSetRangeAddRemove, roaringSetRangeAdjustMeta, roaringSetRangeAddCommitLog]
  - path: adapters/repos/db/roaringsetrange/memtable.go
    symbols: [Memtable, Insert, Delete, Additions, Deletions, Nodes]
  - path: adapters/repos/db/roaringsetrange/segment_node.go
    symbols: [SegmentNode, Key, Additions, Deletions, AdditionsStart, NodeLengthSize]
  - path: adapters/repos/db/roaringsetrange/segment_reader.go
    symbols: [SegmentReader, Read, firstLayer, readEqual, readLessThan, readGreaterThanEqual, mergeGreaterThanEqual, mergeBetween]
  - path: adapters/repos/db/roaringsetrange/segment_cursor.go
    symbols: [SegmentCursor, SegmentCursorMmap, First, Next]
  - path: adapters/repos/db/roaringsetrange/reader.go
    symbols: [InnerReader, CombinedReader, NewCombinedReader, Read]
  - path: adapters/repos/db/roaringsetrange/memtable_reader.go
    symbols: [MemtableReader, Read, read]
  - path: adapters/repos/db/lsmkv/cursor_segment_roaring_set_range.go
    symbols: [newRoaringSetRangeReader, newRoaringSetRangeCursor]
---

# RoaringSetRange：按整数区间存位图与范围候选查询

## 先讲个场景

上一页的 `RoaringSet` 能回答「属性等于某个值的对象有哪些」,但如果用户写的是「价格大于 100」「年份在 2000 到 2010 之间」这样的范围条件,逐值查位图就要把区间里每个整数各查一次再合并——区间一大,查询次数跟着涨。`RoaringSetRange` 把维度倒过来:不再以「属性值」为键存对象集合,而是以「对象 docID 对应的那个整数值」建立结构,让范围查询一次走完。

具体说,它维护的是「整数值 → 拥有这个值的 docID 位图」:一个 docID 在写入时带着它的整数属性值 v,桶里记下「值 v 下有这个 docID」。查询「值 ≥ 100」时,不必枚举 100 到最大值逐个查,而是按整数的二进制位从高位到低位逐段判断——某一位上「已经大于」的分支整段加入,还需要继续比较的分支再往下走。区间外的分支被整段跳过,这正是它相对逐值查询省下的那一步。

这个策略服务于数值属性的范围过滤:过滤求值器把 `GreaterThan` / `LessThan` / `Between` 之类的条件交给它,拿到满足条件的 docID 位图作为 allow list,再交给打分或向量搜索。它为 f21 的位图之上再加一层结构,把「集合成员判断」升级成「区间候选生成」。

这一页盯住三件事:区间位图在段里怎么按整数值分桶存、一次范围查询扫过与跳过了哪些分支、以及多一层区间换来的剪枝究竟省在哪里。

<figure class="wiki-viz" data-viz="weaviate-range-segment-layout" data-kind="array-segments" data-title="范围位图按整数值切分候选的布局"></figure>

## 一句话职责

`Bucket.RoaringSetRangeAdd` 把「docID → 整数值」写进 `roaringsetrange.Memtable` 增删两张表;刷盘时 `Nodes()` 把映射反转成按二进制位组织的位图:key 0 节点存全集 docID 与删除,key 1–64 节点各存「属性值在该位为 1 的 docID 位图」;`SegmentReader.Read` 按操作符把目标值拆成二进制位,用 `mergeGreaterThanEqual` / `mergeBetween` 沿位扫描——目标位为 1 时 And、已进入「大于」区后目标位为 0 时 Or,把区间外的组合整段跳过。

## 机制是什么

### 键值关系是反过来的

`roaringsetrange/memtable.go` 的注释点明关键约束:一个 docID 作为 value,只能有一个整数值作为 key(因此不支持数组类型)。`Memtable` 内部是 `additions map[uint64]uint64`(docID → 属性值)和 `deletions map[uint64]struct{}`。`Insert(key, values)` 把每个 docID 映射到属性值 key;`Delete` 把 docID 从 additions 删掉并记进 deletions。这与 f21 的 RoaringSet 完全不同——那里一个键对应一组 docID 集合,这里一个 docID 对应一个整数值。

读的时候 `Additions()` 把 map 反转回来:遍历 docID→值,按值聚合成 `map[uint64]*sroar.Bitmap`,也就是「值 → docID 位图」。`Deletions()` 则收集所有被删 docID 成一张位图。这就是范围查询能按值分桶的基础:同一属性值的对象被聚到同一张位图里。

### 段节点用一维键分桶

`SegmentNode` 的键只有 0–64,并不是「属性值本身按 0–255 分桶」——这是写页时回源码纠正的关键点。布局是:8 字节节点长度、1 字节键、8 字节 additions 位图长度、位图字节;只有 key 0 额外带 8 字节删除长度与删除位图。`Key()` 读第 8 字节,`Additions()` 从第 9 字节按 uint64 长度指示切出位图,`Deletions()` 只在 key==0 时返回位图。`Memtable.Nodes()` 生成 key 0 节点(存所有 docID 的全集 additions 与 deletions)和 key 1–64 节点(bit+1,存「属性值在第 bit 位为 1 的 docID」位图)。所以磁盘上存的是「按二进制位分桶的位图」,而不是「按属性值分桶」——查询时按位组合这些桶来重建区间,这才是 `mergeGreaterThanEqual` 用 `1<<(bit-1)` 判断目标位的物理基础。节点长度写在最前,让游标能顺序跳过。

游标 `SegmentCursorMmap` 顺序遍历节点:`First` 把偏移归零,`Next` 用 `sn.Len()` 跳过整个节点,返回 `(key, BitmapLayer)`。键是有序的(0–255 递增),这让 segment reader 能按顺序逐桶扫描。

### 范围查询按二进制位剪枝

`SegmentReader.Read` 按 `filters.Operator` 分派:`Equal`、`NotEqual`、`LessThan`、`LessThanEqual`、`GreaterThan`、`GreaterThanEqual` 各有入口,不支持的操作符直接报错。核心是 `mergeGreaterThanEqual` 与 `mergeBetween`:它们从游标逐桶读出该值下的 docID 位图,按目标值的二进制位决定每一步是 And 还是 Or。

以 `mergeGreaterThanEqual(value, all)` 为例:它遍历每个桶(每个 `bit` 代表整数的一位),若 `value & (1<<(bit-1)) != 0`,说明目标在这一位是 1,把结果 `AndConc(layer.Additions)`——只保留在这一位同为 1 的 docID;否则若之前已经 And 过(`ANDed` 为真),就 `OrConc`——把这一位为 0 但更高位已经满足「大于」的 docID 整段加进来。这样一次线性扫桶就能算出「值 ≥ value」的全部 docID,没必要逐值枚举。`mergeBetween` 用两个边界各跑一遍同样的逻辑,最后 `AndNot` 相减得到区间。

### 边界值被特殊处理

`readEqual` 对 `value==0` 转 `readLessThanEqual`、对 `MaxUint64` 转 `readGreaterThanEqual`,因为二进制位技巧在这两个极端会越界。`readLessThan` 对 `value==0` 直接返回空结果(没有值小于 0),`readLessThanEqual(MaxUint64)` 直接返回全部,`readGreaterThan(MaxUint64)` 返回空。这些分支不是冗余——它们挡住了 `value+1` 溢出与 `1<<(bit-1)` 在 bit=0 时的非法移位。

### memtable 侧的查询更简单

`MemtableReader.Read` 不需要位运算:它直接遍历 `additions map[docID]值`,用谓词(如 `k >= value`)判断该 docID 的值是否满足条件,满足就放进 additions 位图;所有 docID 都放进 deletions 位图供上层折叠。这是「内存里按 docID 遍历、磁盘上按值分桶」的分工差异——memtable 小,遍历便宜;段大,才需要位剪枝。

### 读取服务的两条路径

`Bucket.ReaderRoaringSetRange` 决定读哪一层:若 `rangeableRepRebuilt` 为真走内存表示 `readerRoaringSetRangeFromSegmentInMemo`,否则若 `keepSegmentsInMemory` 用内存表示(带一次 emptiness 检查,空则回退磁盘并告警),否则 `readerRoaringSetRangeFromSegments` 走磁盘。两条路径都把磁盘段、刷盘中 memtable、活跃 memtable 的 reader 汇总给 `roaringsetrange.NewCombinedReader`,由它并发读各 reader 再合并。`CombinedReader.Read` 按 reader 数量分派:0 个返回空、1 个直接取、多个则用错误组并发读、再按预算合并位图。

`RebuildRangeableSegmentInMemory` 能从磁盘段重建内存表示并切换读路径,但有一个闸门 `ErrRangeableRepUnpopulatedAfterRebuild`:若重建结果为空而磁盘段还在,拒绝发布、继续走磁盘——宁可慢,不可错。

<figure class="wiki-viz" data-viz="weaviate-range-query-trace" data-kind="trace-path" data-title="按区间查候选时扫过与跳过的轨迹"></figure>

## 数据结构长什么样

### `roaringsetrange.Memtable`

两个 map:`additions map[uint64]uint64`(docID→属性值)、`deletions map[uint64]struct{}`。`Insert` 每个值都覆盖(docID 唯一),`Delete` 先从 additions 删、再记 deletions。`Additions()` 按值聚合成位图,`Deletions()` 收集所有删除 docID。`Nodes()` 在刷盘时把整张表构造成若干 `MemtableNode`,注释里用 8 个 goroutine 并行按位分片处理 additions。

### `SegmentNode`

单字节键 + 位图的布局:固定开销是 8(长度)+1(键)+8(additions 长度)=17 字节,之后是 additions 位图字节;key 0 还要再带 8 字节删除长度与删除位图。`Key()` 读第 8 字节,`Additions()` 从第 9 字节按 uint64 长度指示切出位图,`Deletions()` 只在 key==0 时返回位图、其余返回 nil。节点长度写在最前,让游标能顺序跳过。

### `SegmentReader` 与游标

`SegmentReader` 只持一个 `SegmentCursor`。游标抽象只有 `First()` 与 `Next()`,各返回 `(uint8, BitmapLayer, bool)`。mmap 游标直接在字节切片上按 `Len()` 前进,pread 游标用带缓冲的 reader 与可复用节点缓冲(最多 256KB,`segmentCursorPreadMaxBufferSize`)逐节点读。两者对 reader 暴露同一接口,范围查询逻辑不关心底层是 mmap 还是 pread。

### `CombinedReader` 的汇聚

`InnerReader` 接口只暴露 `Read(ctx, value, operator) -> BitmapLayer + release`;`CombinedReader` 把多个 inner reader 的层按预算并发读出,合并成最终位图。读路径把磁盘段、flushing、active memtable 全塞进这个汇聚器,所以一次范围查询天然覆盖所有层,和 f21 的逐层折叠是同一套思想的不同实现。

### 三张图对应的三组结构视角

布局图看的是「范围位图按值分桶、每桶一张 docID 位图」;轨迹图看的是「一次 ≥ 查询在二进制位上哪些桶被 And、哪些被整段 Or」;差异图看的是「全量位图逐值查与范围位图按位剪枝在段访问次数上的差」。三者分别对应存储、查询、收益。

### 位图键与属性值的对应方式

要特别澄清「键到底是属性值还是二进制位」这个容易踩空的点。`Memtable.Nodes()` 里,key 0 节点的 additions 是所有 docID 的全集、deletions 是所有被删 docID;key 1–64 节点则是「属性值在第 bit 位为 1 的 docID」位图,其中节点键 = bit+1。也就是说,一个属性值 v 并不独占一个节点,而是被拆到它所有置位的 bit 节点里;查询时把目标值的二进制位与这些节点组合,才能重建出「值等于 v」的 docID 集合。举例:值 5(二进制 101)的 docID 同时出现在 bit0 节点和 bit2 节点,查询 Equal(5) 时 `mergeBetween(5,6)` 对两个边界各跑一遍按位 And/Or,相减后得到恰好命中 5 的 docID。这与 f21「一个键一张集合位图」的直觉不同——Range 策略存的是「按位分解的倒排」,用组合换来了按区间整段剪枝的能力。

### 节点长度的双重作用

`SegmentNode.Len()` 写在节点最前 8 字节,既供游标在 mmap 字节切片上跳过整个节点,也供 pread 游标确定该读多少字节。`segmentCursorPreadMaxBufferSize` 把 pread 读缓冲限制在 256KB,并点明「调大缓冲不会省读取,达到这个尺寸的节点本来就直读进节点缓冲」。`newRoaringSetRangeCursor` 为压缩路径只分配 1 个节点缓冲(顺序处理),`newRoaringSetRangeReader` 为查询路径分配 2 个——注释解释查询时 reader 会「一边取下一个节点、一边合并上一个节点的位图」,两个缓冲避免前一个还没消费就被覆盖。这是并发读与顺序读在缓冲策略上的分野。

## 怎么实现的

### 第一步:写入走增量与 WAL

`Bucket.RoaringSetRangeAdd(key, values...)` 先 `CheckStrategyRoaringSetRange`,拿活跃 memtable 后调 `roaringSetRangeAdd`:先 `roaringSetRangeAddCommitLog(key, values, nil)`——把 key 按大端写 8 字节,构造 `NewSegmentNodeList(keyBuf, additions, deletions)` 交给 commit log;再 `m.roaringSetRange.Insert(key, values)` 更新内存表;`roaringSetRangeAdjustMeta(len(values))` 按「每 entry 最多 2 字节」估算 `m.size`。删除走 `roaringSetRangeRemove`,additions 传 nil、deletions 传实际值;同时增删用 `roaringSetRangeAddRemove`。

### 第二步:刷盘把映射反转成位图

刷盘时 `Nodes()` 把 docID→值 的映射按值聚合:先收集所有删除 docID 成 nnDeletions 位图,再按 docID 的高位把 additions 分成 64 个段并行处理,每段构造一张「某值下有哪些 docID」的位图。写出的 `SegmentNode` 键就是那个整数值,位图就是拥有它的 docID 集合。这一反转是范围查询能按值分桶的关键。

### 第三步:reader 选取与并发汇聚

`ReaderRoaringSetRange` 按 `rangeableRepRebuilt` / `keepSegmentsInMemory` / 磁盘三条路选 reader。`readerRoaringSetRangeFromSegments` 先 `GetConsistentView` 固定视图,给每个磁盘段建 `newRoaringSetRangeReader()`,再附加 flushing 与 active memtable 的 reader,最后 `NewCombinedReader(readers, view.ReleaseView, concurrency.SROAR_MERGE, logger)`。内存路径类似,但 reader 来自 `roaringSetRangeSegmentInMemory.Readers(bitmapBufPool)`。

### 第四步:单次查询的操作符分派

`CombinedReader.Read` 与 `SegmentReader.Read` 都按 `filters.Operator` 分派六种操作符。`SegmentReader` 为每个操作符写了专门的读法:Equal 用 `mergeBetween(value, value+1)`,NotEqual 先算 Equal 再 `AndNot`,LessThan 用 `AndNot(≥value)`,GreaterThan 用 `mergeGreaterThanEqual(value+1)`。`value+1` 在极端值处被前面的边界分支挡住,不会溢出。

### 第五步:按位 And/Or 的剪枝细节

`mergeGreaterThanEqual` 的核心是 `ANDed` 标志:目标值为 1 的位,结果与该桶位图 And;目标位为 0 且已经 And 过(即更高位已经「大于」),结果与该桶位图 Or。这样「在更高位已经严格大于目标」的所有分支被整段纳入,而「更高位相等、当前位小于」的分支被跳过。位图位运算一次处理一整桶 docID,比逐值查询省掉的是「枚举区间内每个整数、分别查桶、再合并」那一整串工作。

### 第六步:memtable 的谓词过滤

`MemtableReader.Read` 把六种操作符变成谓词闭包(`k==value`、`k!=value`、`k<value` 等),`read(predicate)` 遍历 additions map 把满足谓词的 docID 放进结果位图。这里没有位剪枝——memtable 小,直接遍历更简单;位剪枝只在大的磁盘段上有收益。

### 第七步:区间外的整段跳过

因为段节点按值键 0–255 有序,游标顺序扫描时,一旦数值位判断表明后续桶不可能满足查询,`ANDed` 状态会让它们走「跳过」逻辑——既不 And 也不 Or。这一步是相对 f21「全量位图逐值查」的直接收益:范围查询只展开命中区间对应的桶,区间外不打开位图、不做 And/Or。

## 一次操作里数据怎么变

以「docID 7 的整数属性值为 130,查询值 ≥ 128」为例。第一刻,`RoaringSetRangeAdd(130, 7)` 把 `(key=130, addition=[7])` 写进 WAL 的 `SegmentNodeList`,再 `Insert` 到 memtable 的 `additions[7]=130`。此刻查询若立刻来,`MemtableReader` 遍历 additions,用谓词 `k>=128` 判断 7 的值 130 满足,把它放进结果位图——不用等刷盘。

第二刻,memtable 刷盘。`Nodes()` 把 `additions[7]=130` 反转成「值 130 → 位图 {7}」的 `SegmentNode`,键为 130,写入段文件。若多个 docID 同为 130,它们会聚在同一节点位图里,一次位运算就能整体处理。

第三刻,范围查询 `≥128`。`SegmentReader.firstLayer` 取最早的位图作为累加基底;随后 `mergeGreaterThanEqual(128, base)` 顺序读每个值桶:值 128 的桶(二进制 10000000)在最高位与目标同为 1,And 进来;值 129–255 的桶更高位已经「大于」,在目标为 0 的低位上走 Or 整段纳入;值 0–127 的桶在最高位不同且没有更高位可比较,被跳过。结果是所有值 ≥128 的 docID 位图。

第四刻,`CombinedReader` 把磁盘段结果与 flushing、active memtable 的 `MemtableReader` 结果按层合并,得到最终 allow list。过滤求值器拿这张位图去打分或做向量搜索的候选过滤。区间外的桶从未被打开——这就是多一层区间结构换来的剪枝:段访问次数从「区间内每个整数一次」降到「按二进制位扫过若干桶」。

把「≥128」的位判断展开看,会更清楚省在哪。值 130 的 docID 7 落在 bit7(128)节点与 bit1(2)节点。查询 ≥128 时,bit7 位目标为 1:结果与该节点 And,7 被保留;bit6..bit0 目标为 0,而 bit7 已经让 `ANDed` 为真,于是这些位的节点被 Or 进来——凡是更高位已满足「大于 128」的 docID 都被整段纳入。整个过程中,查询只读了 8 个位节点,没有去碰「值 0..127」对应的任何组合。若改用 f21 的逐值方式,枚举 128..MaxUint64 每个整数各查一次位图,次数随区间宽度爆炸。Range 策略用「按位分解」把区间查询的代价压到与整数位数(64)相关,而不是与区间宽度相关。

另外注意删除的折叠路径:memtable 的 `Nodes()` 把被删 docID 集中到 key 0 节点的 deletions,刷盘后 `SegmentReader.firstLayer` 读第一个节点时把 deletions 克隆下来,后续每个 key 节点的 additions 按位 And/Or 累积。若一个 docID 先被加入(在某值里)又被删除,它仍可能出现在按位节点的 additions 里,但 key 0 的 deletions 会在合并时把它压掉——这与 f21「先删后加」的折叠语义一脉相承,只是负向信息集中存放而非每层一份。

<figure class="wiki-viz" data-viz="weaviate-range-cost-diff" data-kind="state-diff" data-title="全量位图与范围位图在区间查询下的耗时差异"></figure>

## 关键取舍

**反转键值 vs 保持集合语义**:把「docID→值」在刷盘时反转成「值→docID 位图」,换来按值分桶与位剪枝;代价是同一 docID 的不同属性要各自成桶,且不支持数组类型(注释明确约束)。这是为范围查询专门优化的-layout。

**位剪枝 vs 逐值枚举**:段上用二进制位 And/Or 一次算完整段范围,省掉枚举区间每个整数;但实现复杂,要处理 0 与 MaxUint64 的边界、要维护 `ANDed` 状态。对小 memtable 则不值得,直接谓词遍历。

**内存服务 vs 磁盘服务**:`keepSegmentsInMemory` 与 `RebuildRangeableSegmentInMemory` 让读走内存表示更快;但重建结果为空时必须拒绝发布(`ErrRangeableRepUnpopulatedAfterRebuild`),继续走磁盘。宁可慢,不可返回错结果。

**并发汇聚 vs 顺序折叠**:`CombinedReader` 用错误组并发读多个 reader,再按预算合并;相比 f21 逐层顺序折叠,它用更多并发换更低延迟,代价是并发与预算管理的复杂度。

## 边界与常见误解

- **误解:范围位图以属性值为键、值为 docID 集合,和 RoaringSet 完全一样**。不一样。`RoaringSet` 的键是「属性值 + 编码」、值是 docID 集合;Range 的 memtable 存 `docID→值` 的反转映射,段里键是单个字节的整数值、值是该值下的 docID 位图,且删除集中在 key 0。

- **误解:`value+1` 在查询里总是安全**。`readLessThan(0)`、`readGreaterThan(MaxUint64)`、`readEqual(0/MaxUint64)` 都要特判,否则 `value+1` 溢出或 `1<<(bit-1)` 在 bit=0 时非法移位。这些分支是正确性护栏,不是冗余。

- **误解:一个 docID 可以有多个整数值**。不支持。`roaringsetrange/memtable.go` 注释明确:docID 作为 value 只能对应一个 key,所以数组类型不走这个策略。

- **误解:重建内存表示失败也能提升性能**。不能。`ErrRangeableRepUnpopulatedAfterRebuild` 规定重建为空而磁盘段还在时拒绝发布、继续走磁盘;否则空内存表示会让范围查询返回错结果。

- **误解:范围查询要打开区间内每个值桶**。不是。`mergeGreaterThanEqual` / `mergeBetween` 按二进制位判断,「更高位已严格大于」的分支整段 Or 纳入,区间外的桶直接跳过,段访问次数远小于区间内整数个数。

- **误解:pread 查询游标只用一个缓冲就够了**。不够。`newRoaringSetRangeReader` 明确分配 2 个节点缓冲,因为查询时一边取下一个节点、一边合并上一个节点的位图;只有压缩路径 `newRoaringSetRangeCursor` 顺序处理,才用 1 个缓冲。

- **误解:memtable 里的删除也按位分桶**。不按。`Memtable.Nodes()` 把所有被删 docID 集中到 key 0 节点的 deletions,按位节点只携带 additions;删除的折叠依赖 key 0 节点,与 f21 每层各带一份删除位图不同。

## 源码落点

写入入口在 `adapters/repos/db/lsmkv/bucket_roaring_set_range.go`(`RoaringSetRangeAdd`/`Remove`/`ReaderRoaringSetRange`/`RebuildRangeableSegmentInMemory`),memtable 在 `memtable_roaring_set_range.go`;区间查询核心在 `adapters/repos/db/roaringsetrange/` 下:`memtable.go` 讲反转映射、`segment_node.go` 讲一维键节点、`segment_reader.go` 讲按位 And/Or 剪枝、`segment_cursor.go` 讲顺序扫描、`reader.go` 与 `memtable_reader.go` 讲多层汇聚与谓词过滤。这些路径都在 `adapters/repos/db/` 下,与 f21 的位图策略同源。

## 参考

- [Weaviate RoaringSetRange 区间查询实现](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/roaringsetrange)
- [Roaring Bitmap 原始论文](https://arxiv.org/abs/1402.6407)
- [Weaviate 过滤与 allow list 文档](https://docs.weaviate.io/weaviate/search/filters)

## 与主核 / AI 的关系

RoaringSetRange 是数值范围过滤的底座:`GreaterThan` / `Between` 这类条件由它生成候选位图,再交给 BM25 打分或向量搜索过滤。往上,倒排搜索器与 Explorer(见 c01/c02)把它产出的 allow list 与关键词、向量两路结果组合。对 AI 侧而言,范围策略保证了「数值条件能在图搜索之前先剪掉大量候选」——没有它,带数值过滤的语义检索只能先全量召回再逐条判断,延迟会随库规模线性增长。
