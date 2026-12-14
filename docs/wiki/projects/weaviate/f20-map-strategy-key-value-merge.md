---
project: weaviate
feature: map-strategy-key-value-merge
title: Map 策略：键值映射与两路有序段流归并
page_type: feature
schema_version: 2
refs:
  - path: adapters/repos/db/lsmkv/bucket.go
    symbols: [MapSet, MapSetMulti, MapList, MapDeleteKey, mapListFromConsistentView, loadAllTombstones]
  - path: adapters/repos/db/lsmkv/memtable.go
    symbols: [appendMapSorted, mapPairScratch, keyMap]
  - path: adapters/repos/db/lsmkv/binary_search_tree_map.go
    symbols: [binarySearchTreeMap, insert, sortAndDedupValues, compareMapPairByKey]
  - path: adapters/repos/db/lsmkv/strategies_map.go
    symbols: [MapPair, Size, EncodeBytes, FromBytes, mapDecoder, mapEncoder, DoMultiReusable]
  - path: adapters/repos/db/lsmkv/compactor_map.go
    symbols: [compactorMap, newCompactorMapCollection, writeKeys, writeIndividualNode, cleanupValues, requiresSorting]
  - path: adapters/repos/db/lsmkv/strategies_map_sorted_merger.go
    symbols: [sortedMapMerger, newSortedMapMerger, findSegmentWithLowestKey, doKeepTombstonesReusable, reset]
---

# Map 策略：键值映射与两路有序段流归并

## 先讲个场景

你已经看过 Replace 桶:它把「一个 UUID 对应一整个对象」当作一行,新值直接盖住旧值。现在换一种数据形态:假设要为某个属性维护一张「行键 → 一组键值对」的表,比如行键是属性名、里面装着 docID 到词频的映射,或者行键是某个倒排键、里面是一串子键到载荷的对应。这种数据不是「一行一个值」,而是「一行一张小表」,用 Replace 桶就得把整张表序列化成一个大值,改一个子键也要重写整行——读写放大都很重。

Map 策略就是为这种形态准备的:`Bucket.MapSet` 接受一个行键和一个 `MapPair`,把「子键 + 子值」作为一个独立单元追加进去;同一行可以攒成百上千个这样的单元,读的时候 `Bucket.MapList` 把它们整理成一张去重后的映射返回。它和 Replace 共享同一套 memtable → WAL → segment 的 LSM 骨架(见 f13/f14/f15/f16),区别只在「一个键下挂的是单值还是一组键值对」,以及由此带来的合并方式:Replace 按行键比新旧,Map 要额外按下层子键排序归并。

这一页盯住 Map 策略的两个真正卡点。第一,键值对在内存表和段文件里到底怎么排、子键有序这件事由谁保证;第二,两个段合并时,源码用什么办法把两路有序子键流线性扫完,而不是把全部键值对倒进内存重新排序。读完你会明白,Map 策略的「快」不是来自某种神奇索引,而是来自「子键有序 + 双游标归并 + 稳定去重」这三件事的组合。

把场景再具体一点:假设一篇文档要记「出现过的每个词 → 该词在这篇文档里的频率」。一篇文档可能出现上千个词,每个词都要单独更新频率。若用 Replace 桶,只能把整张词频表序列化成一个大值,改一个词的频率就得读出整行、反序列化、改一个字段、再整个写回;如果是多个写请求并发改同一篇文档的不同词,还会互相覆盖。Map 桶把「一个词 → 一个频率」当作独立的 `MapPair` 追加,不同词的写互不干扰,同一词的多次写在读时靠稳定排序取最后一份。这就是「一行一张小表」相对「一行一个大值」的实质优势:写放大从整行降到单对,并发冲突也从整行粒度降到子键粒度。代价是读整行时要解码所有对并归并去重——所以 Map 策略适合「整行取出、很少单行点查」的访问模式。

<figure class="wiki-viz" data-viz="weaviate-map-pair-layout" data-kind="array-segments" data-title="映射桶键值对在内存与段中的连续排布布局"></figure>

## 一句话职责

`Bucket.MapSet` 经 `getActiveMemtableForWrite` 把一个 `MapPair` 交给 `Memtable.appendMapSorted`,后者先经 `commitlog.append` 预写再把它插进 `binarySearchTreeMap`;刷段后 `compactorMap.writeKeys` 用两个 `segmentCursorCollectionReusable` 双游标扫过两路有序段流,由 `sortedMapMerger.findSegmentWithLowestKey` 逐对选出最小子键、同键取最新段那份,整条合并路径不需要全量重排序。

## 机制是什么

### 一行不是一值,而是一组有序键值对

Map 策略的最小单元是 `MapPair`,字段只有三个:`Key`、`Value` 和 `Tombstone`。两个字节长字段各用一个 uint16 长度前缀,所以 `MapPair.Size` 算出的字节数是 `2 + len(Key) + 2 + len(Value)`;源码对每个键和值都做了 `>= math.MaxUint16` 的溢出检查,超过就返回错误——这决定了 Map 桶不适合装超大的值。落盘时 `MapPair.EncodeBytes` 按「键长、键、值长、值」的顺序写进一个字节缓冲,读时 `MapPair.FromBytes` 反过来切出来。

注意「一行」和「一对」是两个层次:行键(rowKey)是给 `Bucket.MapSet` 的第一个参数,决定这批键值对归到哪一行;子键是 `MapPair.Key`,决定这一行内部的顺序。真正参与归并排序的是子键,不是行键。这也是 Map 策略和 Replace 策略最本质的差别:Replace 的 `segmentReplaceNode` 只有一层主键,Map 的 `segmentCollectionNode` 则在主键下面挂了一个 `values` 切片,每个元素都是一个编码后的 `MapPair`。

### 内存侧:追加有序、读取才去重

写入路径上,`Bucket.MapSet` 拿活跃 memtable 后调 `appendMapSorted`,`MapSetMulti` 则在一个锁内循环调用它。`appendMapSorted` 做三件事:先用 `mapPairScratch` 这个复用的字节缓冲把 `MapPair` 编码,再把它包成一个 `segmentCollectionNode` 交给 `commitlog.append` 预写,最后 `keyMap.insert(key, pair)` 把原始 `MapPair` 插进一棵 `binarySearchTreeMap`。这里的 `mapPairScratch` 和 `mapValueScratch` 都是复用缓冲:注释明确 commit log 会先序列化节点再返回,所以这些 scratch 可以安全地被下一次写覆盖——省掉了每写一对就分配一次内存的开销。

关键在「有序」这个词的时机。`binarySearchTreeMap.insert` 只是把新 pair 追加到该行键对应节点的 `values` 切片里,并不在插入时排序;真正的排序与去重发生在读路径 `get` 调用的 `sortAndDedupValues` 里。它先 `slices.IsSortedFunc` 检查,若没排好就 `slices.SortStableFunc` 按 `compareMapPairByKey`(也就是 `bytes.Compare(a.Key, b.Key)`)稳定排序,再「看下一个」把连续同子键的前一份丢掉。稳定排序是必需的:去重保留的是一组相同子键里的最后一份,只有在插入顺序被保留时,「最后一份」才等于「最新写入」。源码注释还指出一个快路径——若 Map 子键是大端 docID,它们本就升序到达,`IsSortedFunc` 为真就直接跳过排序。

### 读侧:跨段收集,再按子键归并

`Bucket.MapList` 先 `GetConsistentView` 固定一个一致的段视图,再进 `mapListFromConsistentView`。它用 `disk.getCollectionAndSegments` 把「含有这个行键的段」及其解码后的键值对一起取回(注意注释:在 `StrategyInverted` 下段列表与视图相同,但在 `StrategyMapCollection` 下只会返回真正含该键的段)。对每一段,它用 `MapPair.FromBytes` 解出子键和值,并检查段策略:若是 `StrategyInverted`,走 `FromBytesInverted` 且要额外读属性长度;若是 `StrategyMapCollection`,还要处理历史遗留的「长度为 12 但非墓碑」的坏字节——把它当墓碑(注释关联 issue #4125)。

随后它把活跃 memtable 与刷盘中的 memtable 里 `getMap(key)` 的结果也追加进 `entriesPerSegment`,这样内存与磁盘的贡献就排成了一个二维切片:第一维是「段或 memtable 层」、第二维是该层里已按子键排好序的 `MapPair`。最后 `newSortedMapMerger().do` 把这二维切片归并成一维去重结果。若开了 `legacyRequireManualSorting`,它会先对每层强制 `sort.Slice`——这是为兼容早期「写入时未保证有序」的旧段准备的开关,新桶不需要。

### 合并侧:双游标线性扫,不做全量排序

段合并由 `newCompactorMapCollection` 构造的 `compactorMap` 承担。它持有两个 `segmentCursorCollectionReusable`(注释写明 c1 永远是较老段、冲突时 c2 胜出,因为 Map 沿用 replace 语义),merge 主体在 `writeKeys`:两个游标各 `first()` 取出首个行键,然后进入循环。行键相等时,把两侧 `value` 分别解码成 `MapPair`,必要时按 `requiresSorting` 对两侧子键各排一次序,再 `reset` 一个 `sortedMapMerger` 并调 `doKeepTombstonesReusable` 得到合并后的子键序列;行键不等时,较小的那侧直接 `writeIndividualNode` 写出并 `next()` 推进。每一对写出后都更新 `offset`,最后由 `writeIndexes` 写稀疏索引、`WriteHeader` 写段头与校验和。

这条路径的核心是:无论两侧各有多少键值对,归并都只推进游标、不把数据堆到一张大表里重排。墓碑处理交给 `cleanupValues`:它把关掉墓碑标志的元素用交换方式挪到前面、缩短切片,若一个都不剩就返回 `skip=true` 让整个行键被省略。交换而不是覆盖是有讲究的——注释解释 `segmentCollectionNode` 的 `values` 切片可能被多个节点复用,直接覆盖会让两个位置指向同一块底层数组,写坏数据(关联 issue #3517)。

### 「有序」是分段属性,不是全局属性

要特别说清楚归并的前提:每一层(每个段或 memtable)内部的子键是有序的,而不是所有层拼在一起全局有序。正是「每层局部有序」这个性质,让 `findSegmentWithLowestKey` 只需要比较每层当前游标指向的那一对——每层都保证「后面不会冒出更小的」,于是一个长度为「层数」的小集合就足够决定下一轮输出谁。如果某一层内部乱序,这个假设立刻失效。源码因此用 `requiresSorting` 与 `legacyRequireManualSorting` 两个开关,在旧数据不满足局部有序时补做一次排序,把条件补齐再归并。这是理解「为什么合并只需要双游标而不是全排序」的关键前提:省掉的不是排序本身,而是把排序从「全量数据」缩小到「每一层各自一次」。

### 同一类型服务两种策略

`MapPair` 同时被 Map 桶与倒排桶使用,但读取时按段的 `getStrategy()` 分派到不同解码方法:普通 Map 段走 `FromBytes`,倒排段走 `FromBytesInverted`。后者要求键与值定宽 8 字节、无长度前缀,并且倒排段的属性长度存在独立的 `propLengthsView` 里,要额外读出来拼进值。也就是说,`mapListFromConsistentView` 产出的二维切片里,不同层的元素虽然都是 `MapPair`,字节来源却可能完全不同。这种「同一抽象、按策略分派」的设计让 f07 的倒排帖子列表与 Map 桶的行内映射共享一套归并器,而不需要为倒排再写一套合并逻辑。

<figure class="wiki-viz" data-viz="weaviate-map-merge-machine" data-kind="step-machine" data-title="两路有序段流归并的推进过程"></figure>

## 数据结构长什么样

### `MapPair` 的字节布局

`MapPair.Size` 是精确大小:两个 uint16 长度前缀各 2 字节,加上键与值的实际长度。`EncodeBytes` 写出的字节序列依次是「键长(2B)、键、值长(2B)、值」。这是一个紧凑的变长编码:没有字段对齐、没有填充,一对键值对只比它的裸字节多 4 字节。`FromBytes` 读完后会校验 `read == len(in)`,不一致就报 `inconsistent map pair`——这是防止损坏段被静默误读的一道闸。

倒排策略还有一个 `EncodeBytesInverted` / `FromBytesInverted` 变体:它要求键和值都恰好 8 字节,省掉长度前缀,直接「8 字节键 + 8 字节值」拼成 16 字节。这就是 `bucket.go` 里 `StrategyInverted` 段走 `FromBytesInverted` 的原因——倒排帖子列表的 docID 和载荷天然定宽,没必要付 4 字节前缀。Map 桶与倒排桶共用 `MapPair` 类型,但用了两套编码函数,这是理解「为什么同一个类型有两组 Bytes 方法」的关键。

### `segmentCollectionNode` 与 `values` 切片

段文件里,一个行键对应一个 `segmentCollectionNode`,字段有 `values []value`、`primaryKey []byte` 和 `offset int`。`KeyIndexAndWriteTo` 写出的字节序列是:先 8 字节写 `values` 个数,再对每个 value 写「1 字节墓碑标志 + 8 字节值长度 + 值字节」,最后 4 字节写主键长度和主键。二级键在这里不支持(注释:`collection strategy does not support secondary keys at this time`),这与 Replace 节点的 `secondaryIndexCount` 形成对照。

这个布局意味着:段里的「一行」是一个连续的字节块,块内嵌着若干编码后的 `MapPair`;稀疏索引记的是每个行键的偏移,而不是每个子键的偏移。所以按行键定位是 O(log n) 的索引查找,行内子键则要顺序解码。这是 Map 桶的速度边界:它擅长「取出一行的整张小表」,不擅长「在一行里按子键做单次点查」——后者要解码整行。

### `binarySearchTreeMap` 的内存形态

memtable 里,行键到键值对的映射由 `binarySearchTreeMap[MapPair]` 持有。`insert` 是红黑树插入,节点里 `values []MapPair` 累积该行键下的所有写入;`get` 返回 `sortAndDedupValues(n.values)` 的结果;`flattenInOrder` 在刷盘时按行键中序展开。`binarySearchNodeMap.shallowCopy` 也对 `values` 调一次 `sortAndDedupValues`,保证刷盘途中读到的快照是去重后的。这套结构把「插入快」和「读取有序」分开处理:插入只管 append,排序去重留给读取侧,代价是同一子键可能被写多份、直到合并才物理消除。

### 三张图对应的三组结构视角

布局图看的是「一对键值对在内存缓冲与段字节流里怎么排」;推进图看的是「两个游标的子键谁先出、同键取哪份」;差异图看的是「覆盖同子键与新增子键在 memtable 里各留下什么」。三者分别对应编码层、合并层、写入层,共享同一个 `MapPair` 定义。把它们分开看,才能理解 Map 策略为什么既能高效追加、又能在合并时线性归并。

## 怎么实现的

### 第一步:写入口按策略分发

`Bucket.MapSet` 是单行单对写入口,`MapSetMulti` 是单行多对写入口。两者都先 `getActiveMemtableForWrite` 拿活跃 memtable 并 `incWriterCount`,用 `defer active.decWriterCount()` 保证释放。`MapDeleteKey` 走的是同一条路,只是构造一个 `MapPair{Key: mapKey, Tombstone: true}` 再调 `appendMapSorted`——删除在 LSM 里也是追加,不是原地擦除。

### 第二步:预写日志先于内存树

`appendMapSorted` 先 `checkStrategy(StrategyMapCollection)`,再拿 memtable 锁。它用 `mapPairScratch` 编码出字节,填进 `mapValueScratch[0]`(带上 `Tombstone` 标志),构造 `segmentCollectionNode` 交给 `commitlog.append`。只有当日志落盘成功,才执行 `keyMap.insert(key, pair)` 更新内存树、累加 `m.size` 并 `updateDirtyAt`。这个「先日志后内存」的顺序是崩溃恢复的根基(见 f15)。

### 第三步:重复写靠稳定排序+去重收敛

同一 `rowKey` 同一子键写两次,`keyMap` 的 `values` 里会留两份 `MapPair`。读时 `sortAndDedupValues` 按子键稳定排序,再丢掉每组相同子键的前一份,只留最后一份——也就是最新写。这意味着覆盖写并不修改旧 pair,而是「再追加一份、读时把旧的比下去」。墓碑同理:`mapDecoder.Do` 用 `seenKeys` 计数,重复的键只留最后一份,若最后一份带 `Tombstone` 就整个跳过,实现逻辑删除。

### 第四步:刷段时把去重结果写成段节点

刷盘路径(`memtable_flush.go`)对 `StrategyMapCollection` 调 `flattenInOrder`,把每个行键下的 `values` 经 `MapPair.EncodeBytes` 写进段。`segmentCollectionNode.KeyIndexAndWriteTo` 写出行键块与稀疏索引项。这一步产出的段,子键已经是排好序的——这正是后面「两路有序段流」里「有序」的来源。历史遗留段可能是乱序的,由 `sg.mapRequiresSorting` 标记,合并时补做排序。

### 第五步:两路归并的行键层

`compactorMap.writeKeys` 的两个游标 `c1`、`c2` 各从 `first()` 开始。行键相等时进合并分支:两侧 `value` 解码成 `MapPair`,若 `requiresSorting` 为真就各排一次序,然后交给归并器;行键不等时,较小的一侧直接写出并推进。循环直到两侧都耗尽。每写出一个行键块,`offset` 更新为 `ki.ValueEnd`。

### 第六步:子键层的双游标归并

`sortedMapMerger.findSegmentWithLowestKey` 是子键层的核心。它在每一轮里扫所有输入层(这里是两侧),跳过已耗尽的层,找出子键最小的那份;遇到相等子键,就把较早层(current best)的游标先 `++` 丢弃,再把指针指向较晚层——「最右即最新」优先。`doKeepTombstonesReusable` 反复调用它直到所有层耗尽,把结果写进复用的 `output`。因为它保留墓碑,合并阶段才能再由 `cleanupValues` 统一决定是否清掉。

### 第七步:墓碑清理与整行省略

`cleanupValues` 若 `cleanupTombstones` 关闭就原样返回;打开时把非墓碑元素交换到前面、缩短切片,剩 0 个就返回 `skip=true`。合并器据此跳过整个行键,不写任何节点。这解释了为什么 Map 桶的删除不会立刻释放磁盘空间:只有在该行键参与的那次合并里,墓碑才有机会被清掉;若旧版本还在不参与合并的更老段里,删除依然保留(注释明确不保证空间回收)。

### 第八步:收尾写索引与校验和

写出所有行键后,`writeIndexes` 用累积的 `kis` 写稀疏索引,`do` 再 `WriteHeader` 写段头(策略标记为 `StrategyMapCollection`)、`WriteChecksum` 写校验和。整个过程被 `compactor.AbortCheckEveryN` 周期性检查 `ctx.Err()`,可被取消。至此两个旧段被合并成一个子键全局有序、墓碑被清理的新段,读放大随之下降。

## 一次操作里数据怎么变

以「给行键 `props` 写一对子键 `doc7 → 0.9`」为例。第一刻,`MapSet` 拿到活跃 memtable,`appendMapSorted` 把这对编码成字节、写进 commit log 的 `segmentCollectionNode`,再把它插进 `keyMap` 里行键 `props` 对应的 `values`——此刻数据只在新旧两份里存在:日志是持久副本,内存树是查询入口。

第二刻,查询 `MapList("props")`。它先固定一致视图,再从磁盘各段取 `getCollectionAndSegments`,把每段含 `props` 的块解码成 `MapPair`;扫盘中与刷盘中的 memtable 再各补一份。若某段是倒排策略,还会用 `loadAllTombstones` 收集各层墓碑位图,把被后续层墓碑命中的 docID 标记为 `Tombstone`。所有层的 `MapPair` 汇成二维切片。

第三刻,归并器工作。每层内部若未排序就先排序,然后 `findSegmentWithLowestKey` 逐轮取最小子键、同键取最新层那份。`sortedMapMerger.do` 与合并器用的 `doKeepTombstonesReusable` 的差别就在这里:前者遇到墓碑直接 `continue` 跳过,后者保留墓碑供合并器处理。查询路径要的是「可见结果」,所以墓碑在此消失;合并路径要的是「可重建的层」,所以墓碑暂时保留。

第四刻,memtable 满了触发刷盘,`props` 行的 `values` 被排序去重后写成段节点;段又攒够后进入合并,`compactorMap` 把两个段里 `props` 行各自的 `MapPair` 归并、清墓碑、写成一个新行键块。旧段由 `addSegmentsToAwaitingDrop` 等引用计数归零后回收(见 f18)。一对键值就这样从日志走到内存、走到段、最终在合并里被压实。

把这条路径与 Replace 桶做个对照,差异会更清楚。Replace 桶的同一 UUID 写十次,段里会有十个版本的整行对象,读时倒序找到最新那份即可返回,其它九份要等合并;Map 桶的同一行键写十对不同的子键,段里同样有十份 `MapPair`,但它们不是「十个版本」,而是「十张小表的十个元素」,读时要全部取回、按子键归并,缺一不可。换句话说,Replace 的重复是冗余,可以被覆盖掉;Map 的多数写入是有效数据,不能被丢弃。这正是合并器在相等子键时必须「最右胜出」却不能把其它子键一起丢掉的原因——它只在子键这个粒度上去重,而不在行键这个粒度上裁剪。理解这一点,就理解了为什么 Map 桶的段文件通常比同数据量的 Replace 桶更大、读整行时解码工作更多,却仍然值得用:它换来了子键级的独立更新与并发粒度。

另一个值得盯住的细节是「何时看到新值」。写入 `appendMapSorted` 返回后,数据已在 commit log 与 `keyMap` 里,所以下一次 `MapList` 的 consistent view 若把 active memtable 包含进来,就能立刻看到新 pair;段还没生成,但读路径的 `view.Active.getMap(key)` 补上了这一层。崩溃后内存树丢失,则由 `commitlogger_parser_collection.go` 的 `parseMapNode` 重放 WAL 重建。可见性、持久性、恢复三条线在 Map 桶里分别落在 `keyMap`、commit log 与段文件上,三者用同一个 `MapPair` 编码衔接,这也是为什么 `EncodeBytes`/`FromBytes` 这对函数会被写入、刷盘、恢复、读取四处反复调用。

<figure class="wiki-viz" data-viz="weaviate-map-overwrite-diff" data-kind="state-diff" data-title="覆盖写与新增写在映射桶中的落点差异"></figure>

## 关键取舍

**插入快 vs 读取要排序**:memtable 的 `insert` 只追加、不排序,写入很快;代价是 `get` 每次都要 `sortAndDedupValues`。源码用 `slices.IsSortedFunc` 给大端 docID 场景开了快路径,把这部分代价在有天然有序输入时降到零。这是一个「把复杂度推迟到读取、再尽量摊销掉」的典型取舍。

**保留墓碑 vs 立即清理**:`doKeepTombstonesReusable` 在合并层保留墓碑,让墓碑能遮住更老段的旧值;只有 `cleanupValues` 判断整行可省时才清掉。若合并器在读路径那样直接丢墓碑,更老段的旧值就会「复活」。这里宁可多存一会儿墓碑,也不冒错误返回旧数据的风险。

**共享类型 vs 两套编码**:Map 桶和倒排桶共用 `MapPair`,但分别用 `EncodeBytes` 和 `EncodeBytesInverted`。共享类型省了重复定义,两套编码则让定宽的倒排帖子省掉 4 字节前缀。这是「类型复用、格式分化」的折中——代价是读路径要按段策略分派解码函数。

**双游标归并 vs 全量重排**:合并器不把所有键值对倒进内存排序,而是要求每层子键有序后线性归并。这省了内存峰值,但要求写入侧/刷盘侧维护有序性;为此源码保留了 `requiresSorting` / `legacyRequireManualSorting` 两个兼容开关,专门对付历史上「写着乱序」的旧段。

## 边界与常见误解

- **误解:MapSet 会原地改掉同子键的旧值**。不会。`appendMapSorted` 总是追加一个新 `MapPair`,旧值留在内存切片或旧段里,靠 `sortAndDedupValues` 稳定排序后「保留最后一份」来实现覆盖。物理清理要等合并。

- **误解:合并时会把所有键值对重新排序一遍**。正常路径不会。`writeKeys` 依赖每段子键已有序,用双游标线性归并;只有 `requiresSorting` 为真(兼容旧乱序段)才对两侧各补一次 `sort.Slice`。把归并说成「全排序」是错的。

- **误解:读路径和合并路径对墓碑的处理一样**。不一样。查询用 `sortedMapMerger.do` 遇到墓碑直接跳过;合并用 `doKeepTombstonesReusable` 保留墓碑,再由 `cleanupValues` 决定是否清掉整行。二者目的不同,不能混用。

- **误解:MapPair 的键是行键**。不是。`MapPair.Key` 是行内的子键;行键是 `MapSet` 的第一个参数 `rowKey`,它决定键值对归到哪一行、稀疏索引记的是它的偏移。

- **误解:Map 桶支持二级键**。不支持。`segmentCollectionNode` 的注释明确 collection 策略暂不支持 secondary key,这与 Replace 节点的 `secondaryIndexCount` 不同。因此「按 docID 反查对象」只能走 Replace 桶的二级索引,不能指望 Map 桶直接提供这条路径。

- **误解:Insert 时就排好了序**。没有。`binarySearchTreeMap.insert` 只 `append` 到 `values` 切片,排序发生在 `get` 触发的 `sortAndDedupValues` 与刷盘的 `flattenInOrder` 里。若有人以为写入时子键就有序、在读路径省掉排序,那是对这段代码的误读——源码恰恰把排序推迟到了读取,并用 `IsSortedFunc` 尽量把它摊销掉。

- **误解:Map 子键可以是任意长度**。不行。`EncodeBytes` 对键和值都做 `>= math.MaxUint16` 检查,超过就报 `mapCollection key must be smaller than 65536`。一条 MapPair 的裸字节最多受 uint16 长度前缀约束,超出必须报错而不是截断。

## 源码落点

写路径集中在 `adapters/repos/db/lsmkv/bucket.go`(`MapSet`/`MapSetMulti`/`MapList`/`MapDeleteKey`)与 `memtable.go`(`appendMapSorted`);内存树在 `binary_search_tree_map.go`(`sortAndDedupValues`);编码在 `strategies_map.go`(`MapPair.EncodeBytes`/`FromBytes`);合并主体在 `compactor_map.go`(`writeKeys`/`cleanupValues`)与 `strategies_map_sorted_merger.go`(`findSegmentWithLowestKey`)。这些文件都在 `adapters/repos/db/lsmkv/` 下,与 f13–f19 的 LSM 系列同源。

## 参考

- [Weaviate LSMKV 存储策略源码](https://github.com/weaviate/weaviate/tree/main/adapters/repos/db/lsmkv)
- [Roaring Bitmap 论文: better compression than compressed bitmaps](https://arxiv.org/abs/1603.07486)
- [LSM-tree 经典综述](https://www.cs.umb.edu/~poneil/lsmtree.pdf)

## 与主核 / AI 的关系

Map 策略是 LSMKV 六策略之一,服务于「一行多对」的结构化数据:倒排的属性长度帖子、嵌套对象的子属性映射等都落在它上面。往上,倒排搜索器(见 f07/f21)按子键取出一篇文档的各词频,再交给 BM25 打分(见 c01);再往上,Explorer 把关键词路和向量路的结果融合。对 AI 侧而言,Map 桶本身不产生语义,但它保证了「一个 docID 的属性统计能被高效整行取出」——BM25 的长度归一、混合检索的关键词分支都依赖这条读路径的正确性。
